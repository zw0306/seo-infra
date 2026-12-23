#!/usr/bin/env python3
"""
ga4_ops_query.py — Read-only GA4 Data API (REST) multi-dimensional ops query CLI.

Responsibility:
  Privacy-first replacement for third-party analytics MCPs (e.g. PVUV.ai) in daily
  site operations. Queries GA4 Data API v1beta (and Admin API v1beta for property
  listing) over plain HTTPS/REST using google-auth + requests (zero gRPC dependency),
  supporting multi-dimensional breakdowns, AI referral isolation, event funnels,
  A/B experiment evaluation (optionally joined with own-DB order exports for exact
  net-of-fee RPV), hotspot landing page review, and one-shot daily/weekly ops briefs.

Inputs:
  --property <ID> | --site <domain>   GA4 numeric property ID or domain mapped in sites.json
  --report <type>                     overview | breakdown | ai-referrals | funnel |
                                      experiment | pages | daily-brief | list-properties
  --days <int>                        Lookback window in days ending yesterday (default: 7)
  --sa-file <path>                    Optional Service Account or OAuth authorized_user JSON
  --sites-config <path>               Optional site->property map (default: ~/.config/site-ops/sites.json)
  --format <markdown|json>            Output format (default: markdown)

Credential precedence (matches seo-infra):
  1. GOOGLE_SERVICE_ACCOUNT_JSON env var (raw JSON string)
  2. --sa-file CLI argument
  3. GOOGLE_APPLICATION_CREDENTIALS env var (file path)
  4. ~/.config/site-ops/service-account.json
  5. ~/.config/claude-seo/service-account.json

Outputs:
  stdout: Markdown report or JSON payload (--format json)
  Exit codes: 0 = ok, 1 = API/runtime error, 2 = config/argument/auth missing

Examples:
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --report list-properties
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --property 412345678 --report daily-brief --days 7
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --site notesforadvent.com --report breakdown --dim device --days 14
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --site notesforadvent.com --report ai-referrals --days 30
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --site enhanceimage.org --report funnel --steps "page_view,tool_start,tool_complete,paywall_view,purchase" --breakdown device
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --site notesforadvent.com --report experiment --experiment hero_cta --goal calendar_create --min-exposures 150
  python3 skills/site-daily-ops/scripts/ga4_ops_query.py --site enhanceimage.org --report experiment --experiment paywall_v1 --metric revenue --orders-json orders.json --min-exposures 200 --min-orders 5
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

GA4_READONLY_SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]
GA4_DATA_API_V1BETA = "https://analyticsdata.googleapis.com/v1beta"
GA4_DATA_API_V1ALPHA = "https://analyticsdata.googleapis.com/v1alpha"
GA4_ADMIN_API_V1BETA = "https://analyticsadmin.googleapis.com/v1beta"

DEFAULT_SITES_CONFIG = Path.home() / ".config" / "site-ops" / "sites.json"
DEFAULT_CLAUDE_SEO_CONFIG = Path.home() / ".config" / "claude-seo" / "google-api.json"

AI_REFERRAL_REGEX = (
    r"(?i)(chatgpt|openai|perplexity|claude\.ai|anthropic|gemini\.google|"
    r"copilot\.microsoft|poe\.com|you\.com|phind|kagi|meta\.ai|grok|x\.ai|deepseek)"
)

DIM_MAP: dict[str, list[str]] = {
    "device": ["deviceCategory"],
    "source": ["sessionSourceMedium"],
    "channel": ["sessionDefaultChannelGroup"],
    "country": ["country"],
    "landing": ["landingPagePlusQueryString"],
    "page": ["pagePath"],
    "event": ["eventName"],
    "device_country": ["deviceCategory", "country"],
    "device_source": ["deviceCategory", "sessionDefaultChannelGroup"],
}

BREAKDOWN_DIM_MAP: dict[str, str] = {
    "device": "deviceCategory",
    "channel": "sessionDefaultChannelGroup",
    "source": "sessionSourceMedium",
    "country": "country",
    "landing": "landingPagePlusQueryString",
}


class ConfigError(Exception):
    """Raised on missing credentials, property ID, or invalid user input."""


class GA4ApiError(Exception):
    """Raised on non-2xx GA4 REST API responses."""

    def __init__(self, status_code: int, message: str, raw: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


# ──────────────────────────────────────────────
# Credentials & Site Registry
# ──────────────────────────────────────────────

def _is_usable_credential_json(data: Any) -> bool:
    return isinstance(data, dict) and data.get("type") in ("service_account", "authorized_user")


def load_credential_info(
    sa_file: str | None = None,
    sites_config: dict[str, Any] | None = None,
    search_dirs: list[Path] | None = None,
) -> tuple[dict[str, Any], str]:
    """Load Google Service Account or authorized_user JSON using seo-infra precedence + auto-discovery."""
    raw_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        try:
            return json.loads(raw_json), "env:GOOGLE_SERVICE_ACCOUNT_JSON"
        except json.JSONDecodeError as exc:
            raise ConfigError(f"GOOGLE_SERVICE_ACCOUNT_JSON 不是合法 JSON: {exc}") from exc

    candidates: list[tuple[Path, str]] = []
    if sa_file:
        candidates.append((Path(sa_file).expanduser(), f"--sa-file:{sa_file}"))
    cfg_sa = (sites_config or {}).get("service_account_file") or (sites_config or {}).get("service_account_path")
    if isinstance(cfg_sa, str) and cfg_sa.strip():
        candidates.append((Path(cfg_sa).expanduser(), "config:service_account_path"))
    if DEFAULT_CLAUDE_SEO_CONFIG.exists() and search_dirs is None:
        try:
            cs_cfg = json.loads(DEFAULT_CLAUDE_SEO_CONFIG.read_text(encoding="utf-8"))
            cs_sa = cs_cfg.get("service_account_path") or cs_cfg.get("service_account_file")
            if isinstance(cs_sa, str) and cs_sa.strip():
                candidates.append((Path(cs_sa).expanduser(), "~/.config/claude-seo/google-api.json:service_account_path"))
        except Exception:
            pass
    env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if env_path:
        candidates.append((Path(env_path).expanduser(), "env:GOOGLE_APPLICATION_CREDENTIALS"))

    dirs = search_dirs if search_dirs is not None else [
        Path.home() / ".config" / "site-ops",
        Path.home() / ".config" / "claude-seo",
    ]
    for d in dirs:
        candidates.append((d / "service-account.json", str(d / "service-account.json")))

    for path, label in candidates:
        if path.exists() and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if _is_usable_credential_json(data):
                    return data, label
            except json.JSONDecodeError as exc:
                raise ConfigError(f"凭据文件 {label} 不是合法 JSON: {exc}") from exc

    # Auto-discover standard GCP-downloaded service account JSON files (e.g. project-id-xxxx.json)
    for d in dirs:
        if not d.exists() or not d.is_dir():
            continue
        for path in sorted(d.glob("*.json")):
            if path.name in ("sites.json", "config.json", "service-account.json"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if _is_usable_credential_json(data):
                return data, str(path)

    raise ConfigError(
        "未找到 Google GA4 凭据。请通过以下任一方式提供（只读 scope: analytics.readonly）：\n"
        "  1. 环境变量 GOOGLE_SERVICE_ACCOUNT_JSON（与 seo-infra 共用）\n"
        "  2. 命令行 --sa-file /path/to/service-account.json\n"
        "  3. 环境变量 GOOGLE_APPLICATION_CREDENTIALS 或 sites.json 的 service_account_file\n"
        "  4. 放置任意 Service Account JSON 到 ~/.config/claude-seo/ 或 ~/.config/site-ops/（自动识别，无需重命名或复制多份）"
    )


def build_access_token(cred_info: dict[str, Any], no_proxy: bool = False) -> str:
    """Exchange Service Account or authorized_user credentials for an OAuth2 bearer token."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import credentials as oauth_creds
        from google.oauth2 import service_account
        import requests
    except ImportError as exc:
        raise ConfigError(
            f"缺少 Python 依赖 ({exc})。请安装: pip install google-auth requests"
        ) from exc

    cred_type = cred_info.get("type", "service_account")
    if cred_type == "authorized_user":
        creds = oauth_creds.Credentials.from_authorized_user_info(cred_info, scopes=GA4_READONLY_SCOPES)
    else:
        creds = service_account.Credentials.from_service_account_info(cred_info, scopes=GA4_READONLY_SCOPES)

    session = requests.Session()
    if no_proxy:
        session.trust_env = False
    creds.refresh(Request(session=session))
    if not creds.token:
        raise ConfigError("无法获取 Google OAuth2 access token，请检查凭据有效性。")
    return str(creds.token)


def normalize_domain(domain: str) -> str:
    d = domain.strip().lower()
    d = re.sub(r"^https?://", "", d)
    d = d.split("/")[0]
    if d.startswith("www."):
        d = d[4:]
    return d


def load_sites_config(
    config_path: str | None = None,
    claude_seo_config_path: Path | None = None,
) -> dict[str, Any]:
    """Load site->GA4 mappings, merging ~/.config/claude-seo/google-api.json as base with optional sites.json overrides."""
    merged: dict[str, Any] = {"sites": {}}

    cs_path = claude_seo_config_path if claude_seo_config_path is not None else DEFAULT_CLAUDE_SEO_CONFIG
    if cs_path.exists():
        try:
            cs_data = json.loads(cs_path.read_text(encoding="utf-8"))
            if isinstance(cs_data, dict):
                if isinstance(cs_data.get("service_account_path"), str):
                    merged["service_account_path"] = cs_data["service_account_path"]
                for dom, entry in (cs_data.get("properties") or {}).items():
                    if isinstance(entry, dict) and entry.get("ga4"):
                        merged["sites"][normalize_domain(dom)] = {
                            "domain": normalize_domain(dom),
                            "ga4_property_id": str(entry["ga4"]),
                            "gsc": entry.get("gsc"),
                        }
        except json.JSONDecodeError:
            pass

    path = Path(config_path).expanduser() if config_path else DEFAULT_SITES_CONFIG
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("service_account_file"), str):
                    merged["service_account_file"] = data["service_account_file"]
                raw_sites = data.get("sites", data) if isinstance(data.get("sites"), dict) else {}
                for k, v in raw_sites.items():
                    norm = normalize_domain(k)
                    base = dict(merged["sites"].get(norm, {}))
                    if isinstance(v, (str, int)):
                        base["ga4_property_id"] = str(v)
                    elif isinstance(v, dict):
                        base.update(v)
                    base.setdefault("domain", norm)
                    merged["sites"][norm] = base
        except json.JSONDecodeError as exc:
            raise ConfigError(f"站点配置文件 {path} JSON 解析失败: {exc}") from exc

    return merged


def resolve_property_id(
    property_id: str | None,
    site: str | None,
    sites_config: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Resolve numeric GA4 property ID and optional site metadata."""
    meta: dict[str, Any] = {}
    if property_id:
        pid = property_id.strip()
        if pid.startswith("properties/"):
            pid = pid.split("/", 1)[1]
        if not pid.isdigit():
            raise ConfigError(f"GA4 property ID 应为纯数字（如 412345678），收到: {property_id}")
        return pid, meta

    if not site:
        env_pid = os.environ.get("GA4_PROPERTY_ID", "").strip()
        if env_pid:
            return resolve_property_id(env_pid, None, sites_config)
        raise ConfigError("请提供 --property <GA4数字ID> 或 --site <域名>（需在 ~/.config/site-ops/sites.json 配置映射）。")

    norm = normalize_domain(site)
    sites_map = sites_config.get("sites", sites_config) if isinstance(sites_config, dict) else {}
    for k, v in sites_map.items():
        if normalize_domain(k) == norm:
            if isinstance(v, (str, int)):
                pid = str(v).strip()
                meta = {"domain": norm}
            elif isinstance(v, dict):
                pid = str(v.get("ga4_property_id") or v.get("property_id") or "").strip()
                meta = dict(v)
                meta.setdefault("domain", norm)
            else:
                continue
            if pid.startswith("properties/"):
                pid = pid.split("/", 1)[1]
            if not pid.isdigit():
                raise ConfigError(f"站点 {norm} 的 ga4_property_id 无效: {pid!r}")
            return pid, meta

    raise ConfigError(
        f"未在站点配置中找到域名 {norm}。请直接传 --property <GA4数字ID>，"
        f"或在 {DEFAULT_CLAUDE_SEO_CONFIG} / {DEFAULT_SITES_CONFIG} 中添加映射。"
    )


# ──────────────────────────────────────────────
# REST Client
# ──────────────────────────────────────────────

class GA4RestClient:
    """Thin read-only REST wrapper over GA4 Data API v1beta/v1alpha and Admin API v1beta."""

    def __init__(self, access_token: str, timeout: int = 30, no_proxy: bool = False):
        import requests

        self.timeout = timeout
        self.session = requests.Session()
        if no_proxy:
            self.session.trust_env = False
        self.session.headers.update({
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        })

    def _request(self, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = self.session.request(method, url, json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            try:
                err_json = resp.json()
                msg = err_json.get("error", {}).get("message", resp.text[:400])
            except Exception:
                err_json = None
                msg = resp.text[:400]
            raise GA4ApiError(resp.status_code, f"GA4 API HTTP {resp.status_code}: {msg}", err_json)
        return resp.json()

    def run_report(self, property_id: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{GA4_DATA_API_V1BETA}/properties/{property_id}:runReport"
        return self._request("POST", url, body)

    def run_funnel_report(self, property_id: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{GA4_DATA_API_V1ALPHA}/properties/{property_id}:runFunnelReport"
        return self._request("POST", url, body)

    def list_account_summaries(self) -> dict[str, Any]:
        url = f"{GA4_ADMIN_API_V1BETA}/accountSummaries?pageSize=200"
        return self._request("GET", url)


# ──────────────────────────────────────────────
# Pure Parsing & Statistical Helpers
# ──────────────────────────────────────────────

def compute_date_windows(days: int, end_date_str: str | None = None, today: date | None = None) -> dict[str, str]:
    """Compute current and previous non-overlapping inclusive date ranges."""
    if days < 1 or days > 365:
        raise ConfigError(f"--days 必须在 1..365 之间，收到: {days}")
    ref_today = today or date.today()
    end_d = date.fromisoformat(end_date_str) if end_date_str else (ref_today - timedelta(days=1))
    start_d = end_d - timedelta(days=days - 1)
    prev_end_d = start_d - timedelta(days=1)
    prev_start_d = prev_end_d - timedelta(days=days - 1)
    return {
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "prev_start": prev_start_d.isoformat(),
        "prev_end": prev_end_d.isoformat(),
    }


def parse_ga4_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert GA4 runReport JSON response into flat list of dicts."""
    dim_headers = [h["name"] for h in response.get("dimensionHeaders", [])]
    met_headers = [h["name"] for h in response.get("metricHeaders", [])]
    met_types = [h.get("type", "TYPE_INTEGER") for h in response.get("metricHeaders", [])]

    rows: list[dict[str, Any]] = []
    for r in response.get("rows", []) or []:
        item: dict[str, Any] = {}
        dvals = r.get("dimensionValues", [])
        mvals = r.get("metricValues", [])
        for i, name in enumerate(dim_headers):
            item[name] = dvals[i].get("value", "") if i < len(dvals) else ""
        for i, name in enumerate(met_headers):
            raw = mvals[i].get("value", "0") if i < len(mvals) else "0"
            mtype = met_types[i] if i < len(met_types) else "TYPE_INTEGER"
            if mtype == "TYPE_INTEGER":
                try:
                    item[name] = int(float(raw))
                except ValueError:
                    item[name] = 0
            else:
                try:
                    item[name] = float(raw)
                except ValueError:
                    item[name] = 0.0
        rows.append(item)
    return rows


def pct_delta(curr: float, prev: float) -> float | None:
    if prev == 0:
        return None if curr == 0 else 100.0
    return round((curr - prev) / prev * 100.0, 2)


def estimate_net_revenue(gross: float, orders: int, fee_pct: float = 0.029, fee_fixed: float = 0.30) -> float:
    """Estimate revenue after payment processor fees (only when orders > 0; AdSense/ad revenue is not docked Stripe fees)."""
    if gross <= 0:
        return 0.0
    if orders <= 0:
        return round(gross, 4)
    fees = gross * fee_pct + orders * fee_fixed
    return round(max(0.0, gross - fees), 4)


def build_and_filter(expressions: list[dict[str, Any]]) -> dict[str, Any] | None:
    clean = [e for e in expressions if e]
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    return {"andGroup": {"expressions": clean}}


def string_filter_expr(field: str, value: str, match_type: str = "EXACT", case_sensitive: bool = False) -> dict[str, Any]:
    return {
        "filter": {
            "fieldName": field,
            "stringFilter": {
                "matchType": match_type,
                "value": value,
                "caseSensitive": case_sensitive,
            },
        }
    }


def in_list_filter_expr(field: str, values: list[str], case_sensitive: bool = False) -> dict[str, Any]:
    return {
        "filter": {
            "fieldName": field,
            "inListFilter": {
                "values": values,
                "caseSensitive": case_sensitive,
            },
        }
    }


def two_proportion_p_value(success_a: int, total_a: int, success_b: int, total_b: int) -> float | None:
    """Two-sided normal-approximation p-value for comparing two conversion rates."""
    if total_a <= 0 or total_b <= 0:
        return None
    p1 = success_a / total_a
    p2 = success_b / total_b
    p_pool = (success_a + success_b) / (total_a + total_b)
    if p_pool <= 0.0 or p_pool >= 1.0:
        return 1.0
    se = math.sqrt(p_pool * (1.0 - p_pool) * (1.0 / total_a + 1.0 / total_b))
    if se == 0:
        return 1.0
    z = abs(p1 - p2) / se
    # two-sided p-value from standard normal CDF using erfc
    return round(math.erfc(z / math.sqrt(2.0)), 4)


def aggregate_orders_by_variant(
    orders_payload: Any,
    experiment_key: str,
    fee_pct: float = 0.029,
    fee_fixed: float = 0.30,
) -> dict[str, dict[str, Any]]:
    """
    Aggregate own-DB order records by experiment variant.
    Accepts either:
      - GeFeiSites orders_list format: {"orders": [...]} or list of orders with src.x[experiment_key], amount (minor unit), refunded (minor unit)
      - Generic flat list: [{"variant": "arm_a", "gross": 9.99, "refunded": 0, "currency": "usd", "minor_unit": false}, ...]
    """
    if isinstance(orders_payload, dict):
        items = orders_payload.get("orders") or orders_payload.get("data") or []
    elif isinstance(orders_payload, list):
        items = orders_payload
    else:
        return {}

    agg: dict[str, dict[str, Any]] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status", "paid")).lower()
        if status not in ("paid", "refunded", "completed", "succeeded", ""):
            continue

        variant = row.get("variant")
        if not variant:
            src = row.get("src")
            if isinstance(src, str):
                try:
                    src = json.loads(src)
                except Exception:
                    src = {}
            if isinstance(src, dict):
                x = src.get("x") or {}
                if isinstance(x, dict):
                    variant = x.get(experiment_key)
        if not variant:
            continue
        variant = str(variant).strip()

        if "gross" in row:
            gross = float(row.get("gross") or 0.0)
            refunded = float(row.get("refunded") or 0.0)
        else:
            # GeFeiSites / Stripe minor-unit convention (cents) unless minor_unit is explicitly False
            divisor = 1.0 if row.get("minor_unit") is False else 100.0
            gross = float(row.get("amount") or 0.0) / divisor
            refunded = float(row.get("refunded") or 0.0) / divisor

        after_refund = max(0.0, gross - refunded)
        # Fully refunded order contributes 0 revenue and 0 net orders for conversion count,
        # but payment processor fixed fee may still apply on gross; we deduct estimated fee on net.
        is_net_paid = after_refund > 0
        net_after_fee = estimate_net_revenue(after_refund, 1 if is_net_paid else 0, fee_pct, fee_fixed)

        bucket = agg.setdefault(variant, {"orders": 0, "gross_revenue": 0.0, "after_refund_revenue": 0.0, "net_revenue": 0.0})
        if is_net_paid:
            bucket["orders"] += 1
        bucket["gross_revenue"] = round(bucket["gross_revenue"] + gross, 4)
        bucket["after_refund_revenue"] = round(bucket["after_refund_revenue"] + after_refund, 4)
        bucket["net_revenue"] = round(bucket["net_revenue"] + net_after_fee, 4)
    return agg


def evaluate_experiment_variants(
    exposures_by_variant: dict[str, int],
    goal_by_variant: dict[str, int],
    revenue_by_variant: dict[str, dict[str, Any]],
    metric: str = "conversion",
    baseline: str = "baseline",
    min_exposures: int = 150,
    min_orders: int = 5,
) -> dict[str, Any]:
    """Evaluate A/B experiment variants with strict sample-size guardrails."""
    all_variants = sorted(set(exposures_by_variant) | set(goal_by_variant) | set(revenue_by_variant))
    if baseline in all_variants:
        all_variants.remove(baseline)
        all_variants.insert(0, baseline)

    base_exp = exposures_by_variant.get(baseline, 0)
    base_goal = goal_by_variant.get(baseline, 0)
    base_rev_info = revenue_by_variant.get(baseline, {})
    base_rpv = (base_rev_info.get("net_revenue", 0.0) / base_exp) if base_exp > 0 else 0.0

    rows: list[dict[str, Any]] = []
    for var in all_variants:
        exp = int(exposures_by_variant.get(var, 0))
        goal_u = int(goal_by_variant.get(var, 0))
        conv = round((goal_u / exp) * 100.0, 2) if exp > 0 else 0.0
        rev_info = revenue_by_variant.get(var, {})
        orders = int(rev_info.get("orders", 0))
        gross = round(float(rev_info.get("gross_revenue", 0.0)), 2)
        net = round(float(rev_info.get("net_revenue", 0.0)), 2)
        rpv_gross = round(gross / exp, 4) if exp > 0 else 0.0
        rpv_net = round(net / exp, 4) if exp > 0 else 0.0

        p_val = None
        lift_pct = None
        if var != baseline and base_exp > 0 and exp > 0:
            if metric == "conversion":
                p_val = two_proportion_p_value(base_goal, base_exp, goal_u, exp)
                base_rate = base_goal / base_exp
                var_rate = goal_u / exp
                lift_pct = pct_delta(var_rate, base_rate)
            else:
                lift_pct = pct_delta(rpv_net, base_rpv)

        rows.append({
            "variant": var,
            "is_baseline": var == baseline,
            "exposures": exp,
            "goal_users": goal_u,
            "conversion_rate_pct": conv,
            "orders": orders,
            "gross_revenue": gross,
            "net_revenue": net,
            "rpv_gross": rpv_gross,
            "rpv_net": rpv_net,
            "lift_vs_baseline_pct": lift_pct,
            "p_value": p_val,
        })

    # Sample-size & decision guardrail
    under_sample = [r["variant"] for r in rows if r["exposures"] < min_exposures]
    under_orders = [r["variant"] for r in rows if metric == "revenue" and r["orders"] < min_orders]

    if len(rows) < 2:
        status = "INCOMPLETE"
        summary = "少于 2 个有效分组，无法对比。请确认 GA4 已注册 custom dimension（experiment / variant）且线上有流量进入。"
    elif under_sample or under_orders:
        status = "COLLECTING"
        reasons = []
        if under_sample:
            reasons.append(f"曝光不足 {min_exposures}: {', '.join(under_sample)}")
        if under_orders:
            reasons.append(f"付费单数不足 {min_orders}: {', '.join(under_orders)}")
        summary = f"样本收集中（{'；'.join(reasons)}），严禁提前下结论或全量切换。"
    else:
        if metric == "conversion":
            challengers = [r for r in rows if not r["is_baseline"]]
            sig_wins = [
                r for r in challengers
                if (r["p_value"] is not None and r["p_value"] < 0.05 and (r["lift_vs_baseline_pct"] or 0) > 0)
            ]
            sig_losses = [
                r for r in challengers
                if (r["p_value"] is not None and r["p_value"] < 0.05 and (r["lift_vs_baseline_pct"] or 0) < 0)
            ]
            if sig_wins:
                best = max(sig_wins, key=lambda x: x["conversion_rate_pct"])
                status = "WINNER_CANDIDATE"
                summary = (
                    f"{best['variant']} 转化率 {best['conversion_rate_pct']}% 显著优于 {baseline} "
                    f"（提升 {best['lift_vs_baseline_pct']:+.2f}%, p={best['p_value']}）。建议再核对 14/30 天窗口一致性后决策，原版保留 10% 对照。"
                )
            elif sig_losses:
                status = "BASELINE_HOLDING"
                summary = f"挑战版本显著落后于 {baseline}，建议收掉落后版本并记录进 docs/decisions.md。"
            else:
                status = "INCONCLUSIVE"
                summary = "达到最小曝光但差异未达统计显著（p >= 0.05），继续观察或直接判平收尾。"
        else:
            best = max(rows, key=lambda x: x["rpv_net"])
            status = "READY_FOR_REVIEW"
            summary = (
                f"已满足曝光(≥{min_exposures})与单数(≥{min_orders})门槛。当前扣费后 RPV 最高为 "
                f"{best['variant']}（${best['rpv_net']:.4f}/曝光）。请结合 14/30 天窗口与单笔大单异常值排查后再拍板。"
            )

    return {
        "metric": metric,
        "baseline": baseline,
        "min_exposures": min_exposures,
        "min_orders": min_orders if metric == "revenue" else None,
        "status": status,
        "summary": summary,
        "variants": rows,
    }


def compute_funnel_metrics(step_names: list[str], counts_by_step: dict[str, int]) -> dict[str, Any]:
    """Compute step-by-step funnel conversions and locate the steepest drop-off."""
    steps_out: list[dict[str, Any]] = []
    first_count = counts_by_step.get(step_names[0], 0) if step_names else 0
    prev_count: int | None = None
    worst_drop: dict[str, Any] | None = None

    for idx, step in enumerate(step_names):
        users = int(counts_by_step.get(step, 0))
        step_conv = round((users / prev_count) * 100.0, 2) if (prev_count is not None and prev_count > 0) else (100.0 if idx == 0 and users > 0 else 0.0)
        cum_conv = round((users / first_count) * 100.0, 2) if first_count > 0 else 0.0
        drop_users = (prev_count - users) if prev_count is not None else 0
        drop_pct = round(100.0 - step_conv, 2) if (prev_count is not None and prev_count > 0) else 0.0

        entry = {
            "step": idx + 1,
            "event": step,
            "users": users,
            "step_conv_pct": step_conv,
            "cum_conv_pct": cum_conv,
            "drop_users": max(0, drop_users),
            "drop_pct": max(0.0, drop_pct),
        }
        steps_out.append(entry)

        if idx > 0 and prev_count and prev_count > 0:
            if worst_drop is None or entry["drop_users"] > worst_drop["drop_users"]:
                worst_drop = {
                    "from": step_names[idx - 1],
                    "to": step,
                    "drop_users": entry["drop_users"],
                    "drop_pct": entry["drop_pct"],
                }
        prev_count = users

    return {"steps": steps_out, "biggest_dropoff": worst_drop}


# ──────────────────────────────────────────────
# Report Runners
# ──────────────────────────────────────────────

def report_list_properties(client: GA4RestClient) -> dict[str, Any]:
    raw = client.list_account_summaries()
    props: list[dict[str, str]] = []
    for acc in raw.get("accountSummaries", []) or []:
        acc_name = acc.get("displayName", "")
        for ps in acc.get("propertySummaries", []) or []:
            prop_res = ps.get("property", "")
            pid = prop_res.split("/")[-1] if "/" in prop_res else prop_res
            props.append({
                "property_id": pid,
                "display_name": ps.get("displayName", ""),
                "account": acc_name,
            })
    return {"report": "list-properties", "count": len(props), "properties": props}


def report_overview(client: GA4RestClient, property_id: str, days: int, end_date: str | None = None, fee_pct: float = 0.029, fee_fixed: float = 0.30) -> dict[str, Any]:
    win = compute_date_windows(days, end_date)
    metrics = [
        {"name": "sessions"},
        {"name": "totalUsers"},
        {"name": "engagedSessions"},
        {"name": "engagementRate"},
        {"name": "screenPageViews"},
        {"name": "eventCount"},
        {"name": "ecommercePurchases"},
        {"name": "totalRevenue"},
    ]
    body = {
        "dateRanges": [
            {"startDate": win["start"], "endDate": win["end"], "name": "current"},
            {"startDate": win["prev_start"], "endDate": win["prev_end"], "name": "previous"},
        ],
        "metrics": metrics,
    }
    raw = client.run_report(property_id, body)
    parsed = parse_ga4_rows(raw)
    # GA4 returns rows with implicit dateRange dimension when multiple dateRanges are present
    curr: dict[str, Any] = {}
    prev: dict[str, Any] = {}
    for row in parsed:
        dr = row.get("dateRange", "current")
        if dr in ("date_range_0", "current"):
            curr = row
        else:
            prev = row

    def _m(d: dict[str, Any], key: str) -> float:
        return float(d.get(key, 0) or 0)

    curr_net = estimate_net_revenue(_m(curr, "totalRevenue"), int(_m(curr, "ecommercePurchases")), fee_pct, fee_fixed)
    prev_net = estimate_net_revenue(_m(prev, "totalRevenue"), int(_m(prev, "ecommercePurchases")), fee_pct, fee_fixed)

    summary = {}
    for k in ["sessions", "totalUsers", "engagedSessions", "screenPageViews", "eventCount", "ecommercePurchases"]:
        c_val = int(_m(curr, k))
        p_val = int(_m(prev, k))
        summary[k] = {"current": c_val, "previous": p_val, "delta_pct": pct_delta(c_val, p_val)}

    summary["engagementRate_pct"] = {
        "current": round(_m(curr, "engagementRate") * 100.0, 2),
        "previous": round(_m(prev, "engagementRate") * 100.0, 2),
        "delta_pp": round((_m(curr, "engagementRate") - _m(prev, "engagementRate")) * 100.0, 2),
    }
    summary["totalRevenue"] = {
        "current": round(_m(curr, "totalRevenue"), 2),
        "previous": round(_m(prev, "totalRevenue"), 2),
        "delta_pct": pct_delta(_m(curr, "totalRevenue"), _m(prev, "totalRevenue")),
    }
    summary["estNetRevenue"] = {
        "current": round(curr_net, 2),
        "previous": round(prev_net, 2),
        "delta_pct": pct_delta(curr_net, prev_net),
    }
    return {"report": "overview", "property_id": property_id, "window": win, "summary": summary}


def report_breakdown(
    client: GA4RestClient,
    property_id: str,
    dim_key: str,
    days: int,
    limit: int = 20,
    end_date: str | None = None,
    event_filter: str | None = None,
    device_filter: str | None = None,
    country_filter: str | None = None,
    page_prefix: str | None = None,
    fee_pct: float = 0.029,
    fee_fixed: float = 0.30,
) -> dict[str, Any]:
    if dim_key not in DIM_MAP:
        raise ConfigError(f"不支持的 --dim: {dim_key}，可选: {', '.join(DIM_MAP)}")
    win = compute_date_windows(days, end_date)
    dims = [{"name": d} for d in DIM_MAP[dim_key]]
    filters = []
    if event_filter:
        filters.append(string_filter_expr("eventName", event_filter, "EXACT"))
    if device_filter:
        filters.append(string_filter_expr("deviceCategory", device_filter, "EXACT"))
    if country_filter:
        filters.append(string_filter_expr("country", country_filter, "EXACT"))
    if page_prefix:
        filters.append(string_filter_expr("landingPagePlusQueryString", page_prefix, "BEGINS_WITH"))

    if event_filter or dim_key == "event":
        metrics = [{"name": "eventCount"}, {"name": "totalUsers"}, {"name": "totalRevenue"}]
        order_metric = "eventCount"
    else:
        metrics = [
            {"name": "sessions"},
            {"name": "totalUsers"},
            {"name": "engagedSessions"},
            {"name": "engagementRate"},
            {"name": "ecommercePurchases"},
            {"name": "totalRevenue"},
        ]
        order_metric = "sessions"

    body: dict[str, Any] = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": dims,
        "metrics": metrics,
        "orderBys": [{"metric": {"metricName": order_metric}, "desc": True}],
        "limit": limit,
    }
    dim_filter = build_and_filter(filters)
    if dim_filter:
        body["dimensionFilter"] = dim_filter

    rows = parse_ga4_rows(client.run_report(property_id, body))
    for r in rows:
        if "engagementRate" in r:
            r["engagementRate_pct"] = round(float(r.pop("engagementRate")) * 100.0, 2)
        if "totalRevenue" in r:
            gross = float(r["totalRevenue"])
            orders = int(r.get("ecommercePurchases", 0))
            r["estNetRevenue"] = round(estimate_net_revenue(gross, orders, fee_pct, fee_fixed), 2)
            sess = int(r.get("sessions", 0))
            if sess > 0 and gross > 0:
                r["rpv_net"] = round(r["estNetRevenue"] / sess, 4)

    return {
        "report": "breakdown",
        "property_id": property_id,
        "dim": dim_key,
        "window": {"start": win["start"], "end": win["end"]},
        "filters": {"event": event_filter, "device": device_filter, "country": country_filter, "page_prefix": page_prefix},
        "rows": rows,
    }


def report_ai_referrals(
    client: GA4RestClient,
    property_id: str,
    days: int,
    limit: int = 30,
    end_date: str | None = None,
) -> dict[str, Any]:
    win = compute_date_windows(days, end_date)
    # 1. Total site sessions & Organic Search baseline
    base_body = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "totalUsers"}, {"name": "engagedSessions"}, {"name": "ecommercePurchases"}, {"name": "totalRevenue"}],
        "limit": 20,
    }
    base_rows = parse_ga4_rows(client.run_report(property_id, base_body))
    total_sessions = sum(int(r.get("sessions", 0)) for r in base_rows)
    organic_row = next((r for r in base_rows if r.get("sessionDefaultChannelGroup") == "Organic Search"), {})

    # 2. AI referral sources + landing pages
    ai_body = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": [{"name": "sessionSource"}, {"name": "landingPagePlusQueryString"}],
        "metrics": [
            {"name": "sessions"},
            {"name": "totalUsers"},
            {"name": "engagedSessions"},
            {"name": "engagementRate"},
            {"name": "ecommercePurchases"},
            {"name": "totalRevenue"},
        ],
        "dimensionFilter": string_filter_expr("sessionSource", AI_REFERRAL_REGEX, "PARTIAL_REGEXP", case_sensitive=False),
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": limit,
    }
    ai_rows = parse_ga4_rows(client.run_report(property_id, ai_body))
    by_source: dict[str, dict[str, Any]] = {}
    ai_total_sessions = 0
    ai_total_engaged = 0
    ai_total_purchases = 0
    ai_total_revenue = 0.0

    for r in ai_rows:
        r["engagementRate_pct"] = round(float(r.pop("engagementRate", 0.0)) * 100.0, 2)
        src = r.get("sessionSource", "(unknown)")
        s = int(r.get("sessions", 0))
        eng = int(r.get("engagedSessions", 0))
        pur = int(r.get("ecommercePurchases", 0))
        rev = float(r.get("totalRevenue", 0.0))
        ai_total_sessions += s
        ai_total_engaged += eng
        ai_total_purchases += pur
        ai_total_revenue += rev
        agg = by_source.setdefault(src, {"sessionSource": src, "sessions": 0, "engagedSessions": 0, "ecommercePurchases": 0, "totalRevenue": 0.0})
        agg["sessions"] += s
        agg["engagedSessions"] += eng
        agg["ecommercePurchases"] += pur
        agg["totalRevenue"] = round(agg["totalRevenue"] + rev, 2)

    source_summary = sorted(by_source.values(), key=lambda x: x["sessions"], reverse=True)
    for s in source_summary:
        s["engagementRate_pct"] = round(s["engagedSessions"] / s["sessions"] * 100.0, 2) if s["sessions"] > 0 else 0.0

    org_sessions = int(organic_row.get("sessions", 0))
    org_engaged = int(organic_row.get("engagedSessions", 0))
    return {
        "report": "ai-referrals",
        "property_id": property_id,
        "window": {"start": win["start"], "end": win["end"]},
        "summary": {
            "ai_sessions": ai_total_sessions,
            "ai_share_of_total_pct": round(ai_total_sessions / total_sessions * 100.0, 2) if total_sessions > 0 else 0.0,
            "ai_engagement_rate_pct": round(ai_total_engaged / ai_total_sessions * 100.0, 2) if ai_total_sessions > 0 else 0.0,
            "ai_purchases": ai_total_purchases,
            "ai_revenue": round(ai_total_revenue, 2),
            "organic_sessions": org_sessions,
            "organic_engagement_rate_pct": round(org_engaged / org_sessions * 100.0, 2) if org_sessions > 0 else 0.0,
            "organic_purchases": int(organic_row.get("ecommercePurchases", 0)),
            "organic_revenue": round(float(organic_row.get("totalRevenue", 0.0)), 2),
        },
        "by_source": source_summary,
        "top_landing_pages": ai_rows,
    }


def report_funnel(
    client: GA4RestClient,
    property_id: str,
    steps: list[str],
    days: int,
    breakdown: str | None = None,
    strict_sequential: bool = False,
    end_date: str | None = None,
) -> dict[str, Any]:
    clean_steps = [s.strip() for s in steps if s.strip()]
    if len(clean_steps) < 2:
        raise ConfigError("漏斗至少需要 2 个事件步骤，例如 --steps 'page_view,tool_start,tool_complete'")
    if breakdown and breakdown not in BREAKDOWN_DIM_MAP:
        raise ConfigError(f"不支持的 --breakdown: {breakdown}，可选: {', '.join(BREAKDOWN_DIM_MAP)}")

    win = compute_date_windows(days, end_date)
    mode = "event_users"
    warning = None

    if strict_sequential:
        funnel_steps = [
            {
                "name": step,
                "filterExpression": {
                    "funnelEventFilter": {"eventName": step}
                },
            }
            for step in clean_steps
        ]
        body: dict[str, Any] = {
            "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
            "funnel": {"isOpenFunnel": False, "steps": funnel_steps},
        }
        if breakdown:
            body["funnelBreakdown"] = {"breakdownDimension": {"name": BREAKDOWN_DIM_MAP[breakdown]}, "limit": 10}
        try:
            raw = client.run_funnel_report(property_id, body)
            table = raw.get("funnelTable", {})
            rows = parse_ga4_rows(table)
            return {
                "report": "funnel",
                "mode": "strict_sequential_v1alpha",
                "property_id": property_id,
                "window": {"start": win["start"], "end": win["end"]},
                "steps_requested": clean_steps,
                "breakdown": breakdown,
                "rows": rows,
            }
        except GA4ApiError as exc:
            warning = f"v1alpha runFunnelReport 不可用（{exc}），已自动回退到 v1beta event_users 口径。"

    dims = [{"name": "eventName"}]
    if breakdown:
        dims.append({"name": BREAKDOWN_DIM_MAP[breakdown]})

    body_v1 = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": dims,
        "metrics": [{"name": "totalUsers"}, {"name": "eventCount"}],
        "dimensionFilter": in_list_filter_expr("eventName", clean_steps, case_sensitive=True),
        "limit": 200,
    }
    rows = parse_ga4_rows(client.run_report(property_id, body_v1))

    if not breakdown:
        counts = {r["eventName"]: int(r.get("totalUsers", 0)) for r in rows}
        computed = compute_funnel_metrics(clean_steps, counts)
        return {
            "report": "funnel",
            "mode": mode,
            "warning": warning,
            "property_id": property_id,
            "window": {"start": win["start"], "end": win["end"]},
            "steps": computed["steps"],
            "biggest_dropoff": computed["biggest_dropoff"],
        }

    b_dim = BREAKDOWN_DIM_MAP[breakdown]
    grouped: dict[str, dict[str, int]] = {}
    for r in rows:
        bval = r.get(b_dim, "(unknown)")
        grouped.setdefault(bval, {})[r["eventName"]] = int(r.get("totalUsers", 0))

    # Sort segments by first-step users descending
    first_step = clean_steps[0]
    ordered_segs = sorted(grouped.items(), key=lambda kv: kv[1].get(first_step, 0), reverse=True)[:10]
    segments = []
    for seg_name, step_map in ordered_segs:
        comp = compute_funnel_metrics(clean_steps, step_map)
        segments.append({"segment": seg_name, **comp})

    return {
        "report": "funnel",
        "mode": mode,
        "warning": warning,
        "property_id": property_id,
        "window": {"start": win["start"], "end": win["end"]},
        "breakdown": breakdown,
        "segments": segments,
    }


def report_experiment(
    client: GA4RestClient,
    property_id: str,
    experiment_key: str,
    days: int,
    goal_event: str | None = None,
    exposure_event: str = "experiment_exposure",
    exp_dim: str = "customEvent:experiment",
    var_dim: str = "customEvent:variant",
    metric: str = "conversion",
    baseline: str = "baseline",
    min_exposures: int = 150,
    min_orders: int = 5,
    orders_json_path: str | None = None,
    fee_pct: float = 0.029,
    fee_fixed: float = 0.30,
    end_date: str | None = None,
) -> dict[str, Any]:
    if not experiment_key:
        raise ConfigError("请提供 --experiment <实验名>")
    if metric == "revenue" and not goal_event and not orders_json_path:
        goal_event = "purchase"
    win = compute_date_windows(days, end_date)
    events_needed = [exposure_event]
    if goal_event and goal_event not in events_needed:
        events_needed.append(goal_event)

    body = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": [{"name": "eventName"}, {"name": var_dim}],
        "metrics": [{"name": "totalUsers"}, {"name": "eventCount"}, {"name": "ecommercePurchases"}, {"name": "totalRevenue"}],
        "dimensionFilter": build_and_filter([
            string_filter_expr(exp_dim, experiment_key, "EXACT"),
            in_list_filter_expr("eventName", events_needed, case_sensitive=True),
        ]),
        "limit": 100,
    }
    try:
        rows = parse_ga4_rows(client.run_report(property_id, body))
    except GA4ApiError as exc:
        if exc.status_code == 400 and "customEvent:" in str(exc):
            raise GA4ApiError(
                exc.status_code,
                f"{exc}\n提示：请先在 GA4 后台「管理 → 自定义定义 → 创建自定义维度」中注册事件级自定义维度 "
                f"`experiment` 与 `variant`（生效需等待约 24 小时）。",
                exc.raw,
            ) from exc
        raise

    exposures: dict[str, int] = {}
    goals: dict[str, int] = {}
    ga4_rev: dict[str, dict[str, Any]] = {}
    for r in rows:
        ev = r.get("eventName")
        var = r.get(var_dim, "(not set)")
        if not var or var == "(not set)":
            continue
        if ev == exposure_event:
            exposures[var] = exposures.get(var, 0) + int(r.get("totalUsers", 0))
        if goal_event and ev == goal_event:
            goals[var] = goals.get(var, 0) + int(r.get("totalUsers", 0))
            orders = int(r.get("ecommercePurchases", 0))
            gross = float(r.get("totalRevenue", 0.0))
            if orders > 0 or gross > 0:
                net = estimate_net_revenue(gross, orders, fee_pct, fee_fixed)
                ga4_rev[var] = {"orders": orders, "gross_revenue": gross, "net_revenue": net}

    revenue_source = "ga4"
    revenue_by_var = ga4_rev
    if orders_json_path:
        raw_orders = json.loads(Path(orders_json_path).expanduser().read_text(encoding="utf-8"))
        revenue_by_var = aggregate_orders_by_variant(raw_orders, experiment_key, fee_pct, fee_fixed)
        revenue_source = f"own_db:{orders_json_path}"

    eval_result = evaluate_experiment_variants(
        exposures_by_variant=exposures,
        goal_by_variant=goals,
        revenue_by_variant=revenue_by_var,
        metric=metric,
        baseline=baseline,
        min_exposures=min_exposures,
        min_orders=min_orders,
    )
    return {
        "report": "experiment",
        "property_id": property_id,
        "experiment": experiment_key,
        "exposure_event": exposure_event,
        "goal_event": goal_event,
        "revenue_source": revenue_source,
        "window": {"start": win["start"], "end": win["end"]},
        **eval_result,
    }


def report_pages(
    client: GA4RestClient,
    property_id: str,
    days: int,
    limit: int = 20,
    page_prefix: str | None = None,
    goal_event: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    win = compute_date_windows(days, end_date)
    dim_filter = string_filter_expr("landingPagePlusQueryString", page_prefix, "BEGINS_WITH") if page_prefix else None
    body: dict[str, Any] = {
        "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
        "dimensions": [{"name": "landingPagePlusQueryString"}],
        "metrics": [
            {"name": "sessions"},
            {"name": "totalUsers"},
            {"name": "engagedSessions"},
            {"name": "engagementRate"},
            {"name": "averageSessionDuration"},
            {"name": "ecommercePurchases"},
            {"name": "totalRevenue"},
        ],
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": limit,
    }
    if dim_filter:
        body["dimensionFilter"] = dim_filter
    rows = parse_ga4_rows(client.run_report(property_id, body))

    goal_by_page: dict[str, int] = {}
    if goal_event and rows:
        g_filters = [string_filter_expr("eventName", goal_event, "EXACT")]
        if dim_filter:
            g_filters.append(dim_filter)
        g_body = {
            "dateRanges": [{"startDate": win["start"], "endDate": win["end"]}],
            "dimensions": [{"name": "landingPagePlusQueryString"}],
            "metrics": [{"name": "totalUsers"}],
            "dimensionFilter": build_and_filter(g_filters),
            "limit": limit * 2,
        }
        for gr in parse_ga4_rows(client.run_report(property_id, g_body)):
            goal_by_page[gr["landingPagePlusQueryString"]] = int(gr.get("totalUsers", 0))

    for r in rows:
        r["engagementRate_pct"] = round(float(r.pop("engagementRate", 0.0)) * 100.0, 2)
        r["avgDurationSec"] = round(float(r.pop("averageSessionDuration", 0.0)), 1)
        if goal_event:
            lp = r["landingPagePlusQueryString"]
            gu = goal_by_page.get(lp, 0)
            u = int(r.get("totalUsers", 0))
            r["goal_users"] = gu
            r["goal_rate_pct"] = round(gu / u * 100.0, 2) if u > 0 else 0.0

    return {
        "report": "pages",
        "property_id": property_id,
        "window": {"start": win["start"], "end": win["end"]},
        "page_prefix": page_prefix,
        "goal_event": goal_event,
        "rows": rows,
    }


def _enrich_ad_row(r: dict[str, Any]) -> dict[str, Any]:
    """Attach derived AdSense monetization metrics (imp/sess, CTR, eCPM, Session RPM, $/UV)."""
    sess = int(r.get("sessions", 0) or 0)
    users = int(r.get("totalUsers", 0) or 0)
    pv = int(r.get("screenPageViews", 0) or 0)
    imp = int(r.get("publisherAdImpressions", 0) or 0)
    clk = int(r.get("publisherAdClicks", 0) or 0)
    rev = float(r.get("totalAdRevenue", 0.0) or 0.0)
    r["publisherAdImpressions"] = imp
    r["publisherAdClicks"] = clk
    r["totalAdRevenue"] = round(rev, 2)
    r["ctr_pct"] = round(clk / imp * 100.0, 2) if imp > 0 else 0.0
    r["ecpm"] = round(rev / imp * 1000.0, 2) if imp > 0 else 0.0
    if "sessions" in r:
        r["sessions"] = sess
        r["imp_per_session"] = round(imp / sess, 2) if sess > 0 else 0.0
        r["session_rpm"] = round(rev / sess * 1000.0, 2) if sess > 0 else 0.0
    if "screenPageViews" in r:
        r["screenPageViews"] = pv
        r["pv_per_session"] = round(pv / sess, 2) if sess > 0 else 0.0
        r["imp_per_pv"] = round(imp / pv, 2) if pv > 0 else 0.0
    if "totalUsers" in r:
        r["totalUsers"] = users
        r["rev_per_uv"] = round(rev / users, 5) if users > 0 else 0.0
    return r


def report_ad_monetization(
    client: GA4RestClient,
    property_id: str,
    days: int,
    limit: int = 8,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Deep AdSense monetization diagnostics (returns has_ad_data=False cleanly for non-ad/unapproved sites)."""
    win = compute_date_windows(days, end_date)
    date_ranges = [{"startDate": win["start"], "endDate": win["end"]}]

    tot_mets = [
        {"name": "sessions"},
        {"name": "totalUsers"},
        {"name": "screenPageViews"},
        {"name": "publisherAdImpressions"},
        {"name": "publisherAdClicks"},
        {"name": "totalAdRevenue"},
    ]
    tot_rows = parse_ga4_rows(client.run_report(property_id, {"dateRanges": date_ranges, "metrics": tot_mets}))
    totals_raw = dict(tot_rows[0]) if tot_rows else {}
    imp_tot = int(totals_raw.get("publisherAdImpressions", 0) or 0)
    rev_tot = float(totals_raw.get("totalAdRevenue", 0.0) or 0.0)

    if imp_tot <= 0 and rev_tot <= 0:
        return {
            "report": "ad-monetization",
            "property_id": property_id,
            "window": {"start": win["start"], "end": win["end"]},
            "has_ad_data": False,
            "summary": _enrich_ad_row({
                "sessions": int(totals_raw.get("sessions", 0) or 0),
                "totalUsers": int(totals_raw.get("totalUsers", 0) or 0),
                "screenPageViews": int(totals_raw.get("screenPageViews", 0) or 0),
                "publisherAdImpressions": 0,
                "publisherAdClicks": 0,
                "totalAdRevenue": 0.0,
            }),
        }

    summary = _enrich_ad_row(totals_raw)

    def _q(dims: list[str], mets: list[str], order_met: str, row_limit: int, dim_filter: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "dateRanges": date_ranges,
            "dimensions": [{"name": d} for d in dims],
            "metrics": [{"name": m} for m in mets],
            "orderBys": [{"metric": {"metricName": order_met}, "desc": True}],
            "limit": row_limit,
        }
        if dim_filter:
            body["dimensionFilter"] = dim_filter
        return [_enrich_ad_row(r) for r in parse_ga4_rows(client.run_report(property_id, body))]

    ad_mets = ["publisherAdImpressions", "publisherAdClicks", "totalAdRevenue"]
    full_mets = ["sessions", "totalUsers", "screenPageViews", "publisherAdImpressions", "publisherAdClicks", "totalAdRevenue"]

    by_format = _q(["adFormat"], ad_mets, "totalAdRevenue", 10)
    by_unit_device = _q(["adUnitName", "deviceCategory"], ad_mets, "totalAdRevenue", 12)

    # Roll up adUnitName across devices for accurate share & anomaly detection
    unit_acc: dict[str, dict[str, Any]] = {}
    for row in _q(["adUnitName"], ad_mets, "publisherAdImpressions", 15):
        uname = str(row.get("adUnitName") or "(not set)")
        agg = unit_acc.setdefault(uname, {
            "adUnitName": uname,
            "publisherAdImpressions": 0,
            "publisherAdClicks": 0,
            "totalAdRevenue": 0.0,
        })
        agg["publisherAdImpressions"] += int(row.get("publisherAdImpressions") or 0)
        agg["publisherAdClicks"] += int(row.get("publisherAdClicks") or 0)
        agg["totalAdRevenue"] += float(row.get("totalAdRevenue") or 0.0)
    by_unit = sorted([_enrich_ad_row(v) for v in unit_acc.values()], key=lambda x: x["publisherAdImpressions"], reverse=True)
    for u in by_unit:
        u["imp_share_pct"] = round(u["publisherAdImpressions"] / imp_tot * 100.0, 1) if imp_tot > 0 else 0.0
        u["rev_share_pct"] = round(u["totalAdRevenue"] / rev_tot * 100.0, 1) if rev_tot > 0 else 0.0

    by_device = _q(["deviceCategory"], full_mets, "sessions", 5)
    by_channel = _q(["sessionDefaultChannelGroup"], full_mets, "sessions", 8)
    by_country = _q(["country"], full_mets, "sessions", limit)
    by_landing = _q(["landingPage"], full_mets, "sessions", limit)

    top_country_detail: dict[str, Any] = {}
    top_country_row = next((c for c in by_country if c.get("country") and c.get("country") != "(not set)"), None)
    if top_country_row and int(top_country_row.get("sessions") or 0) >= 50:
        tc_name = str(top_country_row["country"])
        tc_filter = string_filter_expr("country", tc_name, "EXACT")
        tc_by_os = _q(["operatingSystem"], ["sessions", "publisherAdImpressions", "publisherAdClicks", "totalAdRevenue"], "sessions", 6, tc_filter)
        tc_by_device = _q(["deviceCategory"], ["sessions", "screenPageViews", "publisherAdImpressions", "publisherAdClicks", "totalAdRevenue"], "sessions", 4, tc_filter)
        tc_by_format = _q(["adFormat"], ad_mets, "totalAdRevenue", 6, tc_filter)
        top_country_detail = {
            "country": tc_name,
            "sessions": int(top_country_row["sessions"]),
            "totalAdRevenue": top_country_row["totalAdRevenue"],
            "ecpm": top_country_row["ecpm"],
            "session_rpm": top_country_row["session_rpm"],
            "by_os": tc_by_os,
            "by_device": tc_by_device,
            "by_format": tc_by_format,
        }

    return {
        "report": "ad-monetization",
        "property_id": property_id,
        "window": {"start": win["start"], "end": win["end"]},
        "has_ad_data": True,
        "summary": summary,
        "by_format": by_format,
        "by_unit": by_unit[:10],
        "by_unit_device": by_unit_device,
        "by_device": by_device,
        "by_channel": by_channel,
        "by_country": by_country,
        "by_landing": by_landing,
        "top_country_detail": top_country_detail,
    }


def report_daily_brief(
    client: GA4RestClient,
    property_id: str,
    days: int,
    steps: list[str] | None = None,
    goal_event: str | None = None,
    end_date: str | None = None,
    fee_pct: float = 0.029,
    fee_fixed: float = 0.30,
    promo_steps: list[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "report": "daily-brief",
        "property_id": property_id,
        "overview": report_overview(client, property_id, days, end_date, fee_pct, fee_fixed),
        "by_device": report_breakdown(client, property_id, "device", days, limit=10, end_date=end_date, fee_pct=fee_pct, fee_fixed=fee_fixed),
        "by_channel": report_breakdown(client, property_id, "channel", days, limit=10, end_date=end_date, fee_pct=fee_pct, fee_fixed=fee_fixed),
        "by_country": report_breakdown(client, property_id, "country", days, limit=8, end_date=end_date, fee_pct=fee_pct, fee_fixed=fee_fixed),
        "ai_referrals": report_ai_referrals(client, property_id, days, limit=10, end_date=end_date),
        "top_pages": report_pages(client, property_id, days, limit=10, goal_event=goal_event, end_date=end_date),
    }
    if steps:
        out["funnel"] = report_funnel(client, property_id, steps, days, end_date=end_date)
    if promo_steps and len(promo_steps) >= 2:
        out["promo_funnel"] = report_funnel(client, property_id, promo_steps, days, end_date=end_date)
    try:
        ad_data = report_ad_monetization(client, property_id, days, limit=8, end_date=end_date)
        if ad_data.get("has_ad_data"):
            out["ad_monetization"] = ad_data
    except GA4ApiError:
        pass
    return out


# ──────────────────────────────────────────────
# Markdown Formatter
# ──────────────────────────────────────────────

def _fmt_delta(val: float | None, suffix: str = "%") -> str:
    if val is None:
        return "—"
    return f"{val:+.2f}{suffix}"


def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "_（无数据）_"
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(str(x).replace("|", "\\|") for x in r) + " |")
    return "\n".join(lines)


def render_markdown(data: dict[str, Any], site_label: str = "") -> str:
    rtype = data.get("report")
    title_prefix = f"{site_label} · " if site_label else ""

    if rtype == "list-properties":
        rows = [[p["property_id"], p["display_name"], p["account"]] for p in data["properties"]]
        return f"## GA4 可访问属性列表（共 {data['count']} 个）\n\n" + _md_table(["Property ID", "站点名", "所属账号"], rows)

    if rtype == "overview":
        w = data["window"]
        s = data["summary"]
        rows = [
            ["会话数 (sessions)", s["sessions"]["current"], s["sessions"]["previous"], _fmt_delta(s["sessions"]["delta_pct"])],
            ["独立用户 (totalUsers)", s["totalUsers"]["current"], s["totalUsers"]["previous"], _fmt_delta(s["totalUsers"]["delta_pct"])],
            ["有效互动会话 (engagedSessions)", s["engagedSessions"]["current"], s["engagedSessions"]["previous"], _fmt_delta(s["engagedSessions"]["delta_pct"])],
            ["互动率 (engagementRate)", f"{s['engagementRate_pct']['current']}%", f"{s['engagementRate_pct']['previous']}%", _fmt_delta(s["engagementRate_pct"]["delta_pp"], "pp")],
            ["页面浏览 (screenPageViews)", s["screenPageViews"]["current"], s["screenPageViews"]["previous"], _fmt_delta(s["screenPageViews"]["delta_pct"])],
            ["付费单数 (ecommercePurchases)", s["ecommercePurchases"]["current"], s["ecommercePurchases"]["previous"], _fmt_delta(s["ecommercePurchases"]["delta_pct"])],
            ["毛收入 (totalRevenue)", f"${s['totalRevenue']['current']:.2f}", f"${s['totalRevenue']['previous']:.2f}", _fmt_delta(s["totalRevenue"]["delta_pct"])],
            ["扣费估算净收入 (estNetRevenue)", f"${s['estNetRevenue']['current']:.2f}", f"${s['estNetRevenue']['previous']:.2f}", _fmt_delta(s["estNetRevenue"]["delta_pct"])],
        ]
        return (
            f"## {title_prefix}GA4 总览（{w['start']} ~ {w['end']} vs {w['prev_start']} ~ {w['prev_end']}）\n\n"
            + _md_table(["指标", "本期", "上期", "环比"], rows)
        )

    if rtype == "breakdown":
        w = data["window"]
        dim_cols = DIM_MAP[data["dim"]]
        rows_raw = data["rows"]
        if not rows_raw:
            return f"## {title_prefix}GA4 拆维：{data['dim']}（{w['start']} ~ {w['end']}）\n\n_（无数据）_"
        if "eventCount" in rows_raw[0]:
            headers = dim_cols + ["事件数", "独立用户", "收入"]
            rows = [[r[c] for c in dim_cols] + [r["eventCount"], r["totalUsers"], f"${r.get('totalRevenue', 0):.2f}"] for r in rows_raw]
        else:
            headers = dim_cols + ["会话", "用户", "互动率", "订单", "估算净收入"]
            rows = [
                [r[c] for c in dim_cols] + [r["sessions"], r["totalUsers"], f"{r.get('engagementRate_pct', 0)}%", r.get("ecommercePurchases", 0), f"${r.get('estNetRevenue', 0):.2f}"]
                for r in rows_raw
            ]
        return f"## {title_prefix}GA4 拆维：{data['dim']}（{w['start']} ~ {w['end']}）\n\n" + _md_table(headers, rows)

    if rtype == "ai-referrals":
        w = data["window"]
        s = data["summary"]
        out = [
            f"## {title_prefix}AI 助手来源分析（{w['start']} ~ {w['end']}）",
            "",
            f"- **AI 来源总会话**：{s['ai_sessions']}（占全站 {s['ai_share_of_total_pct']}%），互动率 **{s['ai_engagement_rate_pct']}%**，订单 {s['ai_purchases']}，收入 ${s['ai_revenue']:.2f}",
            f"- **对比 Organic Search**：{s['organic_sessions']} 会话，互动率 {s['organic_engagement_rate_pct']}%，订单 {s['organic_purchases']}，收入 ${s['organic_revenue']:.2f}",
            "",
            "### 按 AI 来源拆分",
            _md_table(
                ["来源", "会话", "互动会话", "互动率", "订单", "收入"],
                [[r["sessionSource"], r["sessions"], r["engagedSessions"], f"{r['engagementRate_pct']}%", r["ecommercePurchases"], f"${r['totalRevenue']:.2f}"] for r in data["by_source"]],
            ),
            "",
            "### Top AI 落地页",
            _md_table(
                ["来源", "落地页", "会话", "互动率", "订单"],
                [[r["sessionSource"], r["landingPagePlusQueryString"], r["sessions"], f"{r['engagementRate_pct']}%", r["ecommercePurchases"]] for r in data["top_landing_pages"][:15]],
            ),
        ]
        return "\n".join(out)

    if rtype == "funnel":
        w = data["window"]
        parts = [f"## {title_prefix}漏斗分析（{w['start']} ~ {w['end']}，口径：{data['mode']}）"]
        if data.get("warning"):
            parts.append(f"\n> 注意：{data['warning']}")
        if "steps" in data:
            rows = [[s["step"], s["event"], s["users"], f"{s['step_conv_pct']}%", f"{s['cum_conv_pct']}%", f"-{s['drop_users']} ({s['drop_pct']}%)"] for s in data["steps"]]
            parts.append("\n" + _md_table(["步骤", "事件", "用户数", "单步转化", "累计转化", "流失"], rows))
            bd = data.get("biggest_dropoff")
            if bd:
                parts.append(f"\n- **最大流失环节**：`{bd['from']}` → `{bd['to']}`（流失 {bd['drop_users']} 人，流失率 {bd['drop_pct']}%）")
        elif "segments" in data:
            for seg in data["segments"]:
                parts.append(f"\n### 分组：{seg['segment']}")
                rows = [[s["step"], s["event"], s["users"], f"{s['step_conv_pct']}%", f"{s['cum_conv_pct']}%"] for s in seg["steps"]]
                parts.append(_md_table(["步骤", "事件", "用户数", "单步转化", "累计转化"], rows))
        else:
            parts.append("\n```json\n" + json.dumps(data.get("rows", []), ensure_ascii=False, indent=2) + "\n```")
        return "\n".join(parts)

    if rtype == "experiment":
        w = data["window"]
        rows = [
            [
                f"{r['variant']}{' (对照)' if r['is_baseline'] else ''}",
                r["exposures"],
                r["goal_users"],
                f"{r['conversion_rate_pct']}%",
                r["orders"],
                f"${r['net_revenue']:.2f}",
                f"${r['rpv_net']:.4f}",
                _fmt_delta(r["lift_vs_baseline_pct"]),
                "—" if r["p_value"] is None else r["p_value"],
            ]
            for r in data["variants"]
        ]
        return "\n".join([
            f"## {title_prefix}实验评估：`{data['experiment']}`（{w['start']} ~ {w['end']}）",
            "",
            f"- **判定口径**：`{data['metric']}` | **目标事件**：`{data.get('goal_event') or '—'}` | **收入源**：`{data['revenue_source']}`",
            f"- **当前状态**：`{data['status']}` — {data['summary']}",
            "",
            _md_table(["版本", "曝光人数", "目标人数", "转化率", "净单数", "扣费净收入", "净 RPV", "相对对照", "p 值"], rows),
        ])

    if rtype == "pages":
        w = data["window"]
        has_goal = bool(data.get("goal_event"))
        headers = ["落地页", "会话", "用户", "互动率", "均停留(s)"] + ([f"目标({data['goal_event']})", "目标率"] if has_goal else []) + ["订单", "收入"]
        rows = []
        for r in data["rows"]:
            row = [r["landingPagePlusQueryString"], r["sessions"], r["totalUsers"], f"{r['engagementRate_pct']}%", r["avgDurationSec"]]
            if has_goal:
                row += [r.get("goal_users", 0), f"{r.get('goal_rate_pct', 0)}%"]
            row += [r.get("ecommercePurchases", 0), f"${r.get('totalRevenue', 0):.2f}"]
            rows.append(row)
        return f"## {title_prefix}落地页表现（{w['start']} ~ {w['end']}）\n\n" + _md_table(headers, rows)

    if rtype == "ad-monetization":
        w = data["window"]
        if not data.get("has_ad_data"):
            return f"## {title_prefix}AdSense 变现诊断（{w['start']} ~ {w['end']}）\n\n_（本期无 AdSense 展示或广告收入数据）_"
        s = data["summary"]
        out = [
            f"## {title_prefix}AdSense 变现诊断（{w['start']} ~ {w['end']}）",
            "",
            (
                f"- **核心变现指标**：会话 {s['sessions']:,} | 展示 {s['publisherAdImpressions']:,}（{s['imp_per_session']}/会话）"
                f" | 点击 {s['publisherAdClicks']:,}（CTR {s['ctr_pct']}%）"
                f" | 收入 **${s['totalAdRevenue']:.2f}**"
                f" | eCPM **${s['ecpm']:.2f}** | Session RPM **${s['session_rpm']:.2f}** | 每 UV 价值 **${s['rev_per_uv']:.5f}**"
            ),
            "",
            "### 按广告形态（adFormat）",
            _md_table(
                ["形态", "展示", "点击", "CTR", "收入", "eCPM"],
                [[r["adFormat"], r["publisherAdImpressions"], r["publisherAdClicks"], f"{r['ctr_pct']}%", f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}"] for r in data.get("by_format", [])],
            ),
            "",
            "### 按广告位汇总（adUnitName）",
            _md_table(
                ["广告位", "展示(占比)", "点击", "CTR", "收入(占比)", "eCPM"],
                [
                    [
                        r["adUnitName"],
                        f"{r['publisherAdImpressions']} ({r['imp_share_pct']}%)",
                        r["publisherAdClicks"],
                        f"{r['ctr_pct']}%",
                        f"${r['totalAdRevenue']:.2f} ({r['rev_share_pct']}%)",
                        f"${r['ecpm']:.2f}",
                    ]
                    for r in data.get("by_unit", [])[:8]
                ],
            ),
            "",
            "### 国家变现拆解（Top）",
            _md_table(
                ["国家", "会话", "pv/s", "imp/s", "收入", "eCPM", "sRPM", "$/UV"],
                [[r["country"], r["sessions"], r["pv_per_session"], r["imp_per_session"], f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}", f"${r['session_rpm']:.2f}", f"${r['rev_per_uv']:.5f}"] for r in data.get("by_country", [])],
            ),
            "",
            "### 设备与落地页变现（Top）",
            _md_table(
                ["设备", "会话", "pv/s", "imp/s", "CTR", "收入", "eCPM", "sRPM"],
                [[r["deviceCategory"], r["sessions"], r["pv_per_session"], r["imp_per_session"], f"{r['ctr_pct']}%", f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}", f"${r['session_rpm']:.2f}"] for r in data.get("by_device", [])],
            ),
            "",
            _md_table(
                ["落地页", "会话", "pv/s", "imp/s", "收入", "eCPM", "sRPM"],
                [[r["landingPage"], r["sessions"], r["pv_per_session"], r["imp_per_session"], f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}", f"${r['session_rpm']:.2f}"] for r in data.get("by_landing", [])[:8]],
            ),
        ]
        tc = data.get("top_country_detail") or {}
        if tc.get("country"):
            out += [
                "",
                f"### 头号国家交叉切片：{tc['country']}（{tc['sessions']:,} 会话，${tc['totalAdRevenue']:.2f}，eCPM ${tc['ecpm']:.2f}，sRPM ${tc['session_rpm']:.2f}）",
                _md_table(
                    ["操作系统", "会话", "展示", "imp/s", "收入", "eCPM", "sRPM"],
                    [[r["operatingSystem"], r["sessions"], r["publisherAdImpressions"], r["imp_per_session"], f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}", f"${r['session_rpm']:.2f}"] for r in tc.get("by_os", [])],
                ),
                "",
                _md_table(
                    ["设备", "会话", "imp/s", "收入", "eCPM", "sRPM"],
                    [[r["deviceCategory"], r["sessions"], r["imp_per_session"], f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}", f"${r['session_rpm']:.2f}"] for r in tc.get("by_device", [])],
                ),
                "",
                _md_table(
                    ["广告形态", "展示", "点击", "CTR", "收入", "eCPM"],
                    [[r["adFormat"], r["publisherAdImpressions"], r["publisherAdClicks"], f"{r['ctr_pct']}%", f"${r['totalAdRevenue']:.2f}", f"${r['ecpm']:.2f}"] for r in tc.get("by_format", [])],
                ),
            ]
        return "\n".join(out)

    if rtype == "daily-brief":
        sections = [
            render_markdown(data["overview"], site_label),
            render_markdown(data["by_device"], site_label),
            render_markdown(data["by_channel"], site_label),
            render_markdown(data["by_country"], site_label),
            render_markdown(data["ai_referrals"], site_label),
            render_markdown(data["top_pages"], site_label),
        ]
        if "funnel" in data:
            sections.append(render_markdown(data["funnel"], site_label))
        if "promo_funnel" in data:
            sections.append(render_markdown(data["promo_funnel"], f"{site_label} 站内互推" if site_label else "站内互推"))
        if "ad_monetization" in data:
            sections.append(render_markdown(data["ad_monetization"], site_label))
        return "\n\n---\n\n".join(sections)

    return json.dumps(data, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# CLI Entrypoint
# ──────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Read-only GA4 Data API ops query tool (REST, zero gRPC).")
    p.add_argument("--report", required=True, choices=[
        "overview", "breakdown", "ai-referrals", "funnel", "experiment", "pages", "ad-monetization", "daily-brief", "list-properties"
    ])
    p.add_argument("--property", help="Numeric GA4 property ID (e.g. 412345678)")
    p.add_argument("--site", help="Domain mapped in ~/.config/site-ops/sites.json")
    p.add_argument("--sites-config", help="Path to sites.json registry")
    p.add_argument("--sa-file", help="Path to Google Service Account or OAuth authorized_user JSON")
    p.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    p.add_argument("--end-date", help="Inclusive end date YYYY-MM-DD (default: yesterday)")
    p.add_argument("--dim", default="device", choices=list(DIM_MAP.keys()), help="Dimension for breakdown report")
    p.add_argument("--limit", type=int, default=20, help="Max rows (default: 20)")
    p.add_argument("--event", help="Filter breakdown by exact eventName")
    p.add_argument("--device", help="Filter breakdown by deviceCategory (mobile/desktop/tablet)")
    p.add_argument("--country", help="Filter breakdown by country (e.g. United States)")
    p.add_argument("--page-prefix", help="Filter landingPagePlusQueryString by prefix (e.g. /trend/)")
    p.add_argument("--steps", help="Comma-separated event names for funnel/daily-brief")
    p.add_argument("--promo-steps", help="Comma-separated cross-promo event names for daily-brief (e.g. promo_impression,promo_click)")
    p.add_argument("--breakdown", choices=list(BREAKDOWN_DIM_MAP.keys()), help="Breakdown dim for funnel report")
    p.add_argument("--strict-funnel", action="store_true", help="Use GA4 v1alpha strict sequential runFunnelReport")
    p.add_argument("--experiment", help="Experiment key for experiment report")
    p.add_argument("--goal", help="Goal event name for experiment/pages/daily-brief")
    p.add_argument("--exposure-event", default="experiment_exposure", help="Exposure event name (default: experiment_exposure)")
    p.add_argument("--exp-dim", default="customEvent:experiment", help="GA4 custom dim for experiment key")
    p.add_argument("--var-dim", default="customEvent:variant", help="GA4 custom dim for variant key")
    p.add_argument("--metric", default="conversion", choices=["conversion", "revenue"], help="Experiment decision metric")
    p.add_argument("--baseline", default="baseline", help="Control variant name (default: baseline)")
    p.add_argument("--min-exposures", type=int, default=150, help="Min exposures per variant before judging")
    p.add_argument("--min-orders", type=int, default=5, help="Min paid orders per variant for revenue experiments")
    p.add_argument("--orders-json", help="Optional own-DB orders JSON (GeFeiSites orders_list or flat list) for exact RPV")
    p.add_argument("--fee-pct", type=float, default=0.029, help="Estimated payment fee percentage (default: 0.029)")
    p.add_argument("--fee-fixed", type=float, default=0.30, help="Estimated fixed payment fee per order (default: 0.30)")
    p.add_argument("--format", default="markdown", choices=["markdown", "json"], help="Output format")
    p.add_argument("--json-out", help="Optional path to also write raw JSON output (avoids duplicate API calls in CI)")
    p.add_argument("--md-out", help="Optional path to also write rendered Markdown output")
    p.add_argument("--no-proxy", action="store_true", help="Disable HTTP(S)_PROXY env vars")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        sites_cfg = load_sites_config(args.sites_config)
        cred_info, _ = load_credential_info(args.sa_file, sites_config=sites_cfg)
        token = build_access_token(cred_info, no_proxy=args.no_proxy)
        client = GA4RestClient(token, no_proxy=args.no_proxy)

        if args.report == "list-properties":
            result = report_list_properties(client)
            site_label = ""
        else:
            pid, meta = resolve_property_id(args.property, args.site, sites_cfg)
            site_label = meta.get("domain") or args.site or f"GA4:{pid}"
            steps = [s.strip() for s in args.steps.split(",") if s.strip()] if args.steps else meta.get("funnel_steps")
            promo_steps = [s.strip() for s in args.promo_steps.split(",") if s.strip()] if args.promo_steps else meta.get("promo_steps")
            goal = args.goal or meta.get("goal_event")

            if args.report == "overview":
                result = report_overview(client, pid, args.days, args.end_date, args.fee_pct, args.fee_fixed)
            elif args.report == "breakdown":
                result = report_breakdown(
                    client, pid, args.dim, args.days, args.limit, args.end_date,
                    args.event, args.device, args.country, args.page_prefix, args.fee_pct, args.fee_fixed,
                )
            elif args.report == "ai-referrals":
                result = report_ai_referrals(client, pid, args.days, args.limit, args.end_date)
            elif args.report == "funnel":
                result = report_funnel(client, pid, steps or [], args.days, args.breakdown, args.strict_funnel, args.end_date)
            elif args.report == "experiment":
                result = report_experiment(
                    client, pid, args.experiment or "", args.days, goal,
                    args.exposure_event, args.exp_dim, args.var_dim, args.metric,
                    args.baseline, args.min_exposures, args.min_orders,
                    args.orders_json, args.fee_pct, args.fee_fixed, args.end_date,
                )
            elif args.report == "pages":
                result = report_pages(client, pid, args.days, args.limit, args.page_prefix, goal, args.end_date)
            elif args.report == "ad-monetization":
                result = report_ad_monetization(client, pid, args.days, args.limit, args.end_date)
            elif args.report == "daily-brief":
                result = report_daily_brief(client, pid, args.days, steps, goal, args.end_date, args.fee_pct, args.fee_fixed, promo_steps=promo_steps)
            else:
                raise ConfigError(f"未知报表类型: {args.report}")

        json_text = json.dumps(result, ensure_ascii=False, indent=2)
        md_text = render_markdown(result, site_label)
        if args.json_out:
            jp = Path(args.json_out)
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text(json_text + "\n", encoding="utf-8")
        if args.md_out:
            mp = Path(args.md_out)
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_text(md_text + "\n", encoding="utf-8")

        if args.format == "json":
            print(json_text)
        else:
            print(md_text)
        return 0

    except ConfigError as exc:
        print(f"[配置/参数错误] {exc}", file=sys.stderr)
        return 2
    except GA4ApiError as exc:
        print(f"[GA4 API 错误] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[运行错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
