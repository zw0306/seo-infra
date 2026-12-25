#!/usr/bin/env python3
"""
google_ads_keywords.py — On-demand Google Ads Keyword Planner API (REST v26) CLI & library.

Responsibility:
  Queries Google Ads `KeywordPlanIdeaService` (`generateKeywordIdeas` &
  `generateKeywordHistoricalMetrics`) over plain HTTPS/REST using only
  `google-auth` + `requests` (zero gRPC dependency, no legacy developer-token
  required after the 2026-09-09 developer-token sunset; requires GCP Basic or
  Standard Access on the OAuth project).

Key capabilities:
  1. `ideas`       : Expand seed keywords, a page URL, or a domain into related
                     keywords with exact monthly volume, 12-month trend, competition
                     index, and top-of-page CPC range. Saves standardized JSON/CSV
                     and optionally emits a starter `seo-gate-keywords.json` draft.
  2. `metrics`     : Batch-fetch historical search volume, 3m/12m trend, competition,
                     and CPC for a list of known keywords (stdin/CLI/txt/csv).
  3. `enrich-gsc`  : Read a site's latest `reports/archive/YYYY-MM-DD/gsc.json`
                     (or explicit GSC JSON), isolate Striking Distance queries
                     (default pos 4–20), enrich with Google Ads volume & CPC,
                     optionally expand top seeds for missing content-gap keywords,
                     and output a prioritized SEO action list.
  4. `cache-stats` : Inspect or prune the local 30-day SQLite keyword cache.

Rate-limit & quota safety:
  - Strict client-side rate limiter (default 1.1s between requests, safely under
    Google's 1 QPS KeywordPlanIdeaService ceiling).
  - Exponential backoff retries on HTTP 429 / 5xx (honors `Retry-After`).
  - Local SQLite cache (default `~/.cache/seo-infra/google_ads_keywords.sqlite`,
    30-day TTL): `metrics` & `enrich-gsc` only query uncached keywords, and
    `ideas` responses automatically warm the per-keyword metrics cache.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_API_VERSION = "v26"
ADS_SCOPE = "https://www.googleapis.com/auth/adwords"
DEFAULT_ADS_CONFIG = Path.home() / ".config" / "site-ops" / "google-ads.json"
DEFAULT_ADS_TOKEN = Path.home() / ".config" / "site-ops" / "token_ads.json"
DEFAULT_CACHE_PATH = Path.home() / ".cache" / "seo-infra" / "google_ads_keywords.sqlite"
DEFAULT_CACHE_TTL_DAYS = 30
DEFAULT_MIN_INTERVAL_SEC = 1.1
HISTORICAL_METRICS_BATCH_SIZE = 500
MAX_IDEAS_SEEDS = 20

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
STANDARD_BUCKETS = {0, 50, 500, 5000, 50000, 500000, 5000000, 50000000}

MONTH_NAME_TO_NUM = {
    "JANUARY": 1,
    "FEBRUARY": 2,
    "MARCH": 3,
    "APRIL": 4,
    "MAY": 5,
    "JUNE": 6,
    "JULY": 7,
    "AUGUST": 8,
    "SEPTEMBER": 9,
    "OCTOBER": 10,
    "NOVEMBER": 11,
    "DECEMBER": 12,
}

GEO_PRESETS: dict[str, str] = {
    "US": "2840",
    "USA": "2840",
    "GB": "2826",
    "UK": "2826",
    "CA": "2124",
    "AU": "2036",
    "DE": "2276",
    "FR": "2250",
    "JP": "2392",
    "BR": "2076",
    "IN": "2356",
    "MX": "2484",
    "ES": "2724",
    "IT": "2380",
    "NL": "2528",
    "KR": "2410",
    "TW": "2158",
    "HK": "2344",
    "SG": "2702",
    "ID": "2360",
    "PH": "2608",
    "VN": "2704",
    "PL": "2616",
    "SE": "2752",
}

LANG_PRESETS: dict[str, str] = {
    "EN": "1000",
    "DE": "1001",
    "FR": "1002",
    "ES": "1003",
    "IT": "1004",
    "JA": "1005",
    "JP": "1005",
    "NL": "1010",
    "KO": "1012",
    "PT": "1014",
    "PT-BR": "1014",
    "PT_BR": "1014",
    "PT-PT": "1014",
    "PT_PT": "1014",
    "SV": "1015",
    "ZH": "1017",
    "ZH-CN": "1017",
    "ZH_CN": "1017",
    "ZH-TW": "1018",
    "ZH_TW": "1018",
    "TW": "1018",
    "HK": "1018",
    "ZH-HK": "1018",
    "ZH_HK": "1018",
    "AR": "1019",
    "HI": "1023",
    "ID": "1025",
    "PL": "1030",
    "RU": "1031",
    "UK": "1036",
    "TR": "1037",
    "VI": "1040",
    "FIL": "1042",
    "TL": "1042",
    "TH": "1044",
    "MS": "1102",
}

URL_LOCALE_TO_LANG: dict[str, str] = {
    "en": "en",
    "de": "de",
    "fr": "fr",
    "es": "es",
    "it": "it",
    "ja": "ja",
    "jp": "ja",
    "nl": "nl",
    "ko": "ko",
    "kr": "ko",
    "pt": "pt",
    "pt-br": "pt",
    "pt-pt": "pt",
    "sv": "sv",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "cn": "zh-CN",
    "zh-tw": "zh-TW",
    "tw": "zh-TW",
    "hk": "zh-TW",
    "zh-hk": "zh-TW",
    "ar": "ar",
    "hi": "hi",
    "id": "id",
    "pl": "pl",
    "ru": "ru",
    "uk": "uk",
    "tr": "tr",
    "vi": "vi",
    "th": "th",
    "ms": "ms",
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for", "from",
    "how", "i", "in", "is", "it", "my", "of", "on", "or", "the", "to", "what",
    "when", "where", "which", "who", "why", "with", "you", "your",
}

CSV_COLUMNS = [
    "keyword",
    "avgMonthlySearches",
    "competition",
    "competitionIndex",
    "cpcLowUsd",
    "cpcHighUsd",
    "cpcMidUsd",
    "latestMonth",
    "latestMonthSearches",
    "trend3mPct",
    "trend12mPct",
    "precision",
    "closeVariants",
]

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AdsKeywordError(Exception):
    """Raised on configuration, authentication, or API errors."""


class AdsApiError(AdsKeywordError):
    """Raised on non-2xx Google Ads REST API responses."""

    def __init__(self, status_code: int, message: str, raw: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


# ──────────────────────────────────────────────
# Normalization & Helpers
# ──────────────────────────────────────────────

def clean_customer_id(raw: str | None) -> str:
    return re.sub(r"\D+", "", str(raw or ""))


def slugify_seed(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")
    return slug[:60] or "keywords"


def resolve_geo_constants(geo_spec: str | None) -> list[str]:
    """Resolve comma-separated geo spec (e.g. 'US', 'US,GB', '2840', 'ALL') to API resource names."""
    if not geo_spec:
        return []
    raw = str(geo_spec).strip()
    if not raw or raw.upper() in ("ALL", "GLOBAL", "WORLD", "WORLDWIDE", "NONE"):
        return []
    out: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.startswith("geoTargetConstants/"):
            out.append(tok)
        elif tok.isdigit():
            out.append(f"geoTargetConstants/{tok}")
        else:
            code = GEO_PRESETS.get(tok.upper())
            if not code:
                raise AdsKeywordError(
                    f"Unknown geo code '{tok}'. Use a preset ({', '.join(sorted(GEO_PRESETS))}), "
                    "a numeric Google geo target ID (e.g. 2840), or 'ALL' for worldwide."
                )
            out.append(f"geoTargetConstants/{code}")
    return list(dict.fromkeys(out))


def resolve_lang_constant(lang_spec: str | None) -> str | None:
    """Resolve language spec (e.g. 'en', '1000', 'ALL') to API resource name or None."""
    if not lang_spec:
        return None
    raw = str(lang_spec).strip()
    if not raw or raw.upper() in ("ALL", "ANY", "NONE"):
        return None
    if raw.startswith("languageConstants/"):
        return raw
    if raw.isdigit():
        return f"languageConstants/{raw}"
    code = LANG_PRESETS.get(raw.upper())
    if not code:
        raise AdsKeywordError(
            f"Unknown language code '{raw}'. Use a preset ({', '.join(sorted(LANG_PRESETS))}), "
            "a numeric Google language constant ID (e.g. 1000), or 'ALL'."
        )
    return f"languageConstants/{code}"


def detect_locale_from_url(url: str | None, fallback: str = "en") -> str:
    """Detect target language code from a URL's first path segment (e.g. /es/..., /ar, /tw/...)."""
    raw = str(url or "").strip()
    if not raw:
        return fallback
    path = raw
    if "://" in raw:
        parts = raw.split("/", 3)
        path = "/" + parts[3] if len(parts) > 3 else "/"
    path = path.split("?", 1)[0].split("#", 1)[0]
    first_seg = path.strip("/").split("/", 1)[0].lower()
    if not first_seg:
        return fallback
    return URL_LOCALE_TO_LANG.get(first_seg, fallback)


def _micros_to_usd(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return round(int(val) / 1_000_000.0, 2)
    except (TypeError, ValueError):
        return None


def _pct_delta(curr: float | None, prev: float | None) -> float | None:
    if curr is None or prev is None or prev <= 0:
        return None
    return round((curr - prev) / prev * 100.0, 1)


def classify_volume_precision(volumes: list[int]) -> str:
    non_zero = [v for v in volumes if v > 0]
    if not non_zero:
        return "unknown"
    if all(v in STANDARD_BUCKETS for v in non_zero):
        return "bucketed"
    return "exact"


def parse_monthly_volumes(raw_months: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for item in raw_months or []:
        if not isinstance(item, dict):
            continue
        try:
            year = int(item.get("year") or 0)
        except (TypeError, ValueError):
            continue
        m_raw = item.get("month")
        if isinstance(m_raw, int):
            month = m_raw
        else:
            month = MONTH_NAME_TO_NUM.get(str(m_raw or "").upper(), 0)
        if year <= 0 or not (1 <= month <= 12):
            continue
        try:
            searches = int(item.get("monthlySearches") or 0)
        except (TypeError, ValueError):
            searches = 0
        parsed.append({
            "year": year,
            "month": month,
            "ym": f"{year:04d}-{month:02d}",
            "searches": searches,
        })
    parsed.sort(key=lambda x: (x["year"], x["month"]))
    return parsed


def normalize_keyword_metric(
    text: str,
    metrics: dict[str, Any] | None,
    close_variants: list[str] | None = None,
) -> dict[str, Any]:
    """Normalize a Google Ads keywordIdeaMetrics / keywordMetrics object."""
    m = metrics if isinstance(metrics, dict) else {}
    try:
        avg_monthly = int(m.get("avgMonthlySearches") or 0)
    except (TypeError, ValueError):
        avg_monthly = 0
    comp = str(m.get("competition") or "UNSPECIFIED")
    comp_idx_raw = m.get("competitionIndex")
    try:
        comp_idx = int(comp_idx_raw) if comp_idx_raw not in (None, "") else None
    except (TypeError, ValueError):
        comp_idx = None

    cpc_low = _micros_to_usd(m.get("lowTopOfPageBidMicros"))
    cpc_high = _micros_to_usd(m.get("highTopOfPageBidMicros"))
    if cpc_low is not None and cpc_high is not None:
        cpc_mid = round((cpc_low + cpc_high) / 2.0, 2)
    else:
        cpc_mid = cpc_low if cpc_low is not None else cpc_high

    months = parse_monthly_volumes(m.get("monthlySearchVolumes"))
    latest_month = months[-1]["ym"] if months else None
    latest_searches = months[-1]["searches"] if months else None

    recent_3m_avg: float | None = None
    prev_3m_avg: float | None = None
    trend_3m_pct: float | None = None
    trend_12m_pct: float | None = None

    if len(months) >= 3:
        recent_3m_avg = round(sum(x["searches"] for x in months[-3:]) / 3.0, 1)
    if len(months) >= 6:
        prev_3m_avg = round(sum(x["searches"] for x in months[-6:-3]) / 3.0, 1)
        trend_3m_pct = _pct_delta(recent_3m_avg, prev_3m_avg)
        early_3m_avg = sum(x["searches"] for x in months[:3]) / 3.0
        trend_12m_pct = _pct_delta(recent_3m_avg, early_3m_avg)

    # Exact YoY overrides trend_12m_pct when 13+ months include same month last year
    if len(months) >= 13:
        last_item = months[-1]
        yoy_match = next(
            (x for x in months if x["year"] == last_item["year"] - 1 and x["month"] == last_item["month"]),
            None,
        )
        if yoy_match is not None and yoy_match["searches"] > 0:
            trend_12m_pct = _pct_delta(float(last_item["searches"]), float(yoy_match["searches"]))

    sample_vols = [avg_monthly] + [x["searches"] for x in months]
    return {
        "keyword": str(text).strip(),
        "avgMonthlySearches": avg_monthly,
        "competition": comp,
        "competitionIndex": comp_idx,
        "cpcLowUsd": cpc_low,
        "cpcHighUsd": cpc_high,
        "cpcMidUsd": cpc_mid,
        "latestMonth": latest_month,
        "latestMonthSearches": latest_searches,
        "recent3mAvg": recent_3m_avg,
        "prev3mAvg": prev_3m_avg,
        "trend3mPct": trend_3m_pct,
        "trend12mPct": trend_12m_pct,
        "monthlySearchVolumes": months,
        "precision": classify_volume_precision(sample_vols),
        "closeVariants": list(close_variants or []),
    }


def _extract_ads_error(resp: Any) -> str:
    try:
        data = resp.json()
    except Exception:
        return str(getattr(resp, "text", ""))[:400]
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return str(data)[:400]
    parts = [f"status={err.get('status')}", f"message={err.get('message')}"]
    for detail in err.get("details") or []:
        if not isinstance(detail, dict):
            continue
        for inner in detail.get("errors") or []:
            if isinstance(inner, dict):
                parts.append(f"errorCode={inner.get('errorCode')} ({inner.get('message', '')})")
    return " | ".join(parts)


# ──────────────────────────────────────────────
# Configuration & OAuth Token Loading
# ──────────────────────────────────────────────

def _read_json_if_exists(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise AdsKeywordError(f"配置文件解析失败 ({path}): {exc}") from exc


def resolve_ads_config(
    *,
    config_path: str | Path | None = None,
    customer_id: str | None = None,
    login_customer_id: str | None = None,
    token_file: str | Path | None = None,
    api_version: str | None = None,
    send_dev_token: bool = False,
    developer_token: str | None = None,
) -> dict[str, Any]:
    """Resolve Google Ads config from CLI args, env vars, ~/.config/site-ops/google-ads.json, or ./config.json."""
    cfg_candidates: list[Path] = []
    if config_path:
        cfg_candidates.append(Path(config_path).expanduser())
    env_cfg = os.environ.get("GOOGLE_ADS_CONFIG", "").strip()
    if env_cfg:
        cfg_candidates.append(Path(env_cfg).expanduser())
    cfg_candidates.append(DEFAULT_ADS_CONFIG)
    cfg_candidates.append(Path.cwd() / "config.json")

    merged: dict[str, Any] = {}
    config_dir: Path | None = None
    for p in cfg_candidates:
        if p.is_file():
            merged = _read_json_if_exists(p)
            config_dir = p.parent
            break

    cid = clean_customer_id(
        customer_id
        or os.environ.get("GOOGLE_ADS_CUSTOMER_ID")
        or merged.get("customer_id")
        or merged.get("google_ads_customer_id")
    )
    lcid = clean_customer_id(
        login_customer_id
        or os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
        or merged.get("login_customer_id")
        or merged.get("google_ads_login_customer_id")
    )
    ver = str(
        api_version
        or os.environ.get("GOOGLE_ADS_API_VERSION")
        or merged.get("api_version")
        or DEFAULT_API_VERSION
    ).strip()

    # Token file resolution
    resolved_token: Path | None = None
    token_candidates: list[Path] = []
    if token_file:
        token_candidates.append(Path(token_file).expanduser())
    env_tok = os.environ.get("GOOGLE_ADS_TOKEN_FILE", "").strip()
    if env_tok:
        token_candidates.append(Path(env_tok).expanduser())
    cfg_tok = str(merged.get("token_file") or "").strip()
    if cfg_tok:
        p_tok = Path(cfg_tok).expanduser()
        if not p_tok.is_absolute() and config_dir is not None:
            p_tok = config_dir / p_tok
        token_candidates.append(p_tok)
    if config_dir is not None:
        token_candidates.append(config_dir / "token_ads.json")
    token_candidates.append(Path.cwd() / "token_ads.json")
    token_candidates.append(DEFAULT_ADS_TOKEN)

    for p in token_candidates:
        if p.is_file():
            resolved_token = p
            break

    dev_tok = ""
    if send_dev_token or merged.get("send_developer_token"):
        dev_tok = str(
            developer_token
            or os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN")
            or merged.get("developer_token")
            or merged.get("google_ads_developer_token")
            or ""
        ).strip()

    proxy = str(merged.get("proxy") or "").strip()

    return {
        "customer_id": cid,
        "login_customer_id": lcid,
        "api_version": ver,
        "token_file": resolved_token,
        "developer_token": dev_tok,
        "default_geo": str(merged.get("default_geo") or "US"),
        "default_lang": str(merged.get("default_lang") or "en"),
        "default_network": str(merged.get("default_network") or "GOOGLE_SEARCH"),
        "proxy": proxy,
    }


def load_access_token(
    token_file: Path | None = None,
    *,
    no_proxy: bool = False,
) -> str:
    """Load and auto-refresh an OAuth2 access token with `adwords` scope."""
    try:
        import requests
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError as exc:
        raise AdsKeywordError(
            f"缺少 Python 依赖 ({exc})。请安装: pip install google-auth requests"
        ) from exc

    env_json = os.environ.get("GOOGLE_ADS_TOKEN_JSON", "").strip()
    persisted_path: Path | None = None
    if env_json:
        try:
            info = json.loads(env_json)
        except json.JSONDecodeError as exc:
            raise AdsKeywordError(f"GOOGLE_ADS_TOKEN_JSON 不是合法 JSON: {exc}") from exc
        creds = Credentials.from_authorized_user_info(info, scopes=[ADS_SCOPE])
    elif token_file is not None and token_file.is_file():
        persisted_path = token_file
        creds = Credentials.from_authorized_user_file(str(token_file), scopes=[ADS_SCOPE])
    else:
        raise AdsKeywordError(
            "未找到 Google Ads OAuth token 文件（token_ads.json）。\n"
            "请通过 --token-file、GOOGLE_ADS_TOKEN_FILE、~/.config/site-ops/google-ads.json "
            "或 GOOGLE_ADS_TOKEN_JSON 提供含 adwords scope 的 authorized_user JSON。"
        )

    if not creds.valid:
        if creds.expired and creds.refresh_token:
            session = requests.Session()
            if no_proxy:
                session.trust_env = False
            creds.refresh(Request(session=session))
            if persisted_path is not None:
                try:
                    persisted_path.write_text(creds.to_json(), encoding="utf-8")
                    persisted_path.chmod(0o600)
                except OSError:
                    pass
        else:
            raise AdsKeywordError(
                f"Google Ads token 已失效且缺少 refresh_token ({persisted_path or 'env'})，请重新授权。"
            )
    if not creds.token:
        raise AdsKeywordError("无法获取 Google Ads OAuth2 access token。")
    return str(creds.token)


# ──────────────────────────────────────────────
# Local SQLite Cache (30-day TTL)
# ──────────────────────────────────────────────

class KeywordCache:
    """SQLite cache storing per-keyword historical metrics and seed-idea responses."""

    def __init__(self, path: Path | str = DEFAULT_CACHE_PATH, ttl_days: int = DEFAULT_CACHE_TTL_DAYS):
        self.path = Path(path).expanduser()
        self.ttl_seconds = max(0, int(ttl_days)) * 86400
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=15.0)

    def _init_db(self) -> None:
        with self._connect() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS keyword_metrics_cache (
                    cache_key TEXT PRIMARY KEY,
                    keyword_norm TEXT NOT NULL,
                    geo_key TEXT NOT NULL,
                    lang_key TEXT NOT NULL,
                    network TEXT NOT NULL,
                    fetched_at INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS keyword_ideas_cache (
                    cache_key TEXT PRIMARY KEY,
                    fetched_at INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_metrics_fetched_at ON keyword_metrics_cache(fetched_at)"
            )

    @staticmethod
    def metric_key(keyword: str, geo_constants: list[str], lang_constant: str | None, network: str) -> str:
        kw_norm = " ".join(keyword.strip().lower().split())
        geo_key = ",".join(sorted(geo_constants))
        lang_key = lang_constant or ""
        return f"{kw_norm}|{geo_key}|{lang_key}|{network.upper()}"

    @staticmethod
    def ideas_key(
        seeds: list[str],
        url: str | None,
        site: str | None,
        geo_constants: list[str],
        lang_constant: str | None,
        network: str,
        limit: int,
    ) -> str:
        canonical = json.dumps(
            {
                "seeds": sorted({" ".join(s.strip().lower().split()) for s in seeds if s.strip()}),
                "url": (url or "").strip(),
                "site": (site or "").strip().lower(),
                "geo": sorted(geo_constants),
                "lang": lang_constant or "",
                "network": network.upper(),
                "limit": int(limit),
            },
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get_metrics(
        self,
        keywords: list[str],
        geo_constants: list[str],
        lang_constant: str | None,
        network: str,
        now_ts: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not keywords or self.ttl_seconds <= 0:
            return {}
        now = int(time.time()) if now_ts is None else int(now_ts)
        cutoff = now - self.ttl_seconds
        key_to_norm = {
            self.metric_key(kw, geo_constants, lang_constant, network): " ".join(kw.strip().lower().split())
            for kw in keywords
            if kw.strip()
        }
        if not key_to_norm:
            return {}

        hits: dict[str, dict[str, Any]] = {}
        keys = list(key_to_norm.keys())
        with self._connect() as con:
            # Query in chunks of 400 to stay below SQLite parameter limits
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT cache_key, payload_json FROM keyword_metrics_cache "
                    f"WHERE cache_key IN ({placeholders}) AND fetched_at >= ?",
                    [*chunk, cutoff],
                ).fetchall()
                for ck, payload_json in rows:
                    try:
                        hits[key_to_norm[ck]] = json.loads(payload_json)
                    except json.JSONDecodeError:
                        continue
        return hits

    def put_metrics(
        self,
        items: list[dict[str, Any]],
        geo_constants: list[str],
        lang_constant: str | None,
        network: str,
        now_ts: int | None = None,
    ) -> None:
        if not items:
            return
        now = int(time.time()) if now_ts is None else int(now_ts)
        geo_key = ",".join(sorted(geo_constants))
        lang_key = lang_constant or ""
        net = network.upper()
        rows_to_write: list[tuple[str, str, str, str, str, int, str]] = []
        for item in items:
            kw = str(item.get("keyword") or "").strip()
            if not kw:
                continue
            payload_str = json.dumps(item, ensure_ascii=False)
            aliases = [kw] + [str(v).strip() for v in (item.get("closeVariants") or []) if str(v).strip()]
            seen_norm: set[str] = set()
            for alias in aliases:
                norm = " ".join(alias.lower().split())
                if norm in seen_norm:
                    continue
                seen_norm.add(norm)
                ck = f"{norm}|{geo_key}|{lang_key}|{net}"
                rows_to_write.append((ck, norm, geo_key, lang_key, net, now, payload_str))
        if not rows_to_write:
            return
        with self._connect() as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO keyword_metrics_cache
                (cache_key, keyword_norm, geo_key, lang_key, network, fetched_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_write,
            )

    def get_ideas(self, cache_key: str, now_ts: int | None = None) -> list[dict[str, Any]] | None:
        if self.ttl_seconds <= 0:
            return None
        now = int(time.time()) if now_ts is None else int(now_ts)
        cutoff = now - self.ttl_seconds
        with self._connect() as con:
            row = con.execute(
                "SELECT payload_json FROM keyword_ideas_cache WHERE cache_key = ? AND fetched_at >= ?",
                (cache_key, cutoff),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            return None

    def put_ideas(self, cache_key: str, items: list[dict[str, Any]], now_ts: int | None = None) -> None:
        now = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as con:
            con.execute(
                "INSERT OR REPLACE INTO keyword_ideas_cache (cache_key, fetched_at, payload_json) VALUES (?, ?, ?)",
                (cache_key, now, json.dumps(items, ensure_ascii=False)),
            )

    def stats(self, now_ts: int | None = None) -> dict[str, Any]:
        now = int(time.time()) if now_ts is None else int(now_ts)
        cutoff = now - self.ttl_seconds
        with self._connect() as con:
            m_tot = con.execute("SELECT COUNT(*) FROM keyword_metrics_cache").fetchone()[0]
            m_live = con.execute(
                "SELECT COUNT(*) FROM keyword_metrics_cache WHERE fetched_at >= ?", (cutoff,)
            ).fetchone()[0]
            i_tot = con.execute("SELECT COUNT(*) FROM keyword_ideas_cache").fetchone()[0]
            i_live = con.execute(
                "SELECT COUNT(*) FROM keyword_ideas_cache WHERE fetched_at >= ?", (cutoff,)
            ).fetchone()[0]
        return {
            "cachePath": str(self.path),
            "ttlDays": self.ttl_seconds // 86400,
            "metricsTotal": int(m_tot),
            "metricsFresh": int(m_live),
            "ideasTotal": int(i_tot),
            "ideasFresh": int(i_live),
            "sizeBytes": self.path.stat().st_size if self.path.is_file() else 0,
        }

    def prune(self, now_ts: int | None = None) -> dict[str, int]:
        now = int(time.time()) if now_ts is None else int(now_ts)
        cutoff = now - self.ttl_seconds
        with self._connect() as con:
            m_del = con.execute(
                "DELETE FROM keyword_metrics_cache WHERE fetched_at < ?", (cutoff,)
            ).rowcount
            i_del = con.execute(
                "DELETE FROM keyword_ideas_cache WHERE fetched_at < ?", (cutoff,)
            ).rowcount
        return {"metricsDeleted": int(m_del), "ideasDeleted": int(i_del)}


# ──────────────────────────────────────────────
# Pure-REST Client with 1 QPS Rate Limiter & Retries
# ──────────────────────────────────────────────

class GoogleAdsKeywordClient:
    """Rate-limited pure-REST client for Google Ads KeywordPlanIdeaService."""

    def __init__(
        self,
        *,
        customer_id: str,
        access_token: str,
        login_customer_id: str = "",
        developer_token: str = "",
        api_version: str = DEFAULT_API_VERSION,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        timeout: float = 45.0,
        proxy: str = "",
        no_proxy: bool = False,
        session: Any | None = None,
        sleep_fn: Any = time.sleep,
        monotonic_fn: Any = time.monotonic,
    ):
        self.customer_id = clean_customer_id(customer_id)
        if not self.customer_id:
            raise AdsKeywordError("缺少有效的 Google Ads customer_id。")
        self.access_token = access_token
        self.login_customer_id = clean_customer_id(login_customer_id)
        self.developer_token = developer_token.strip()
        self.api_version = api_version.strip() or DEFAULT_API_VERSION
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff = float(retry_backoff)
        self.timeout = float(timeout)
        self.sleep_fn = sleep_fn
        self.monotonic_fn = monotonic_fn
        self._last_request_ts: float | None = None
        self.request_count = 0

        if session is not None:
            self.session = session
        else:
            import requests

            self.session = requests.Session()
            if no_proxy:
                self.session.trust_env = False
            elif proxy:
                self.session.proxies.update({"http": proxy, "https": proxy})

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.access_token}",
        }
        if self.login_customer_id:
            headers["login-customer-id"] = self.login_customer_id
        if self.developer_token:
            headers["developer-token"] = self.developer_token
        return headers

    def _throttle(self) -> None:
        if self.min_interval_sec <= 0 or self._last_request_ts is None:
            return
        elapsed = self.monotonic_fn() - self._last_request_ts
        if elapsed < self.min_interval_sec:
            self.sleep_fn(self.min_interval_sec - elapsed)

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"https://googleads.googleapis.com/{self.api_version}/customers/{self.customer_id}:{endpoint}"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self._throttle()
            self._last_request_ts = self.monotonic_fn()
            self.request_count += 1
            try:
                resp = self.session.post(url, headers=self._headers(), json=payload, timeout=self.timeout)
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.sleep_fn(min(self.retry_backoff * (2**attempt), 30.0))
                    continue
                raise AdsApiError(0, f"HTTP request failed: {exc}") from exc

            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                wait_sec = self.retry_backoff * (2**attempt)
                retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                if retry_after:
                    try:
                        wait_sec = max(wait_sec, float(retry_after))
                    except ValueError:
                        pass
                self.sleep_fn(min(wait_sec, 30.0))
                continue

            if resp.status_code >= 400:
                raise AdsApiError(
                    resp.status_code,
                    f"Google Ads API HTTP {resp.status_code}: {_extract_ads_error(resp)}",
                    raw=getattr(resp, "text", "")[:500],
                )

            try:
                data = resp.json()
                return data if isinstance(data, dict) else {}
            except Exception as exc:
                raise AdsApiError(resp.status_code, f"Invalid JSON response: {exc}") from exc

        raise AdsApiError(0, f"Google Ads request exhausted retries: {last_exc}")

    def generate_keyword_ideas(
        self,
        *,
        seeds: list[str] | None = None,
        url: str | None = None,
        site: str | None = None,
        geo_constants: list[str] | None = None,
        lang_constant: str | None = None,
        network: str = "GOOGLE_SEARCH",
        include_adult: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clean_seeds = [s.strip() for s in (seeds or []) if s and s.strip()][:MAX_IDEAS_SEEDS]
        clean_url = (url or "").strip()
        clean_site = (site or "").strip()
        if not clean_seeds and not clean_url and not clean_site:
            raise AdsKeywordError("generateKeywordIdeas 至少需要提供 --seed、--url 或 --site 之一。")

        base_body: dict[str, Any] = {
            "includeAdultKeywords": bool(include_adult),
            "keywordPlanNetwork": network.upper(),
        }
        if geo_constants:
            base_body["geoTargetConstants"] = list(geo_constants)
        if lang_constant:
            base_body["language"] = lang_constant

        if clean_seeds and clean_url:
            base_body["keywordAndUrlSeed"] = {"url": clean_url, "keywords": clean_seeds}
        elif clean_seeds:
            base_body["keywordSeed"] = {"keywords": clean_seeds}
        elif clean_url:
            base_body["urlSeed"] = {"url": clean_url}
        else:
            base_body["siteSeed"] = {"site": clean_site}

        target_limit = max(1, min(int(limit), 5000))
        items: list[dict[str, Any]] = []
        seen_kw: set[str] = set()
        page_token: str | None = None

        while len(items) < target_limit:
            page_size = min(1000, target_limit - len(items))
            body = dict(base_body, pageSize=page_size)
            if page_token:
                body["pageToken"] = page_token
            resp = self._post("generateKeywordIdeas", body)
            raw_rows = resp.get("results") or []
            for row in raw_rows:
                text = str(row.get("text") or "").strip()
                if not text:
                    continue
                low = text.lower()
                if low in seen_kw:
                    continue
                seen_kw.add(low)
                items.append(
                    normalize_keyword_metric(
                        text=text,
                        metrics=row.get("keywordIdeaMetrics"),
                        close_variants=row.get("closeVariants"),
                    )
                )
                if len(items) >= target_limit:
                    break
            page_token = resp.get("nextPageToken")
            if not page_token or not raw_rows:
                break

        items.sort(
            key=lambda r: (
                int(r.get("avgMonthlySearches") or 0),
                float(r.get("cpcMidUsd") or 0.0),
            ),
            reverse=True,
        )
        return items

    def generate_historical_metrics(
        self,
        keywords: list[str],
        *,
        geo_constants: list[str] | None = None,
        lang_constant: str | None = None,
        network: str = "GOOGLE_SEARCH",
        include_adult: bool = False,
        batch_size: int = HISTORICAL_METRICS_BATCH_SIZE,
    ) -> list[dict[str, Any]]:
        deduped: list[str] = []
        seen: set[str] = set()
        for kw in keywords:
            cleaned = " ".join(str(kw or "").strip().split())
            if not cleaned:
                continue
            low = cleaned.lower()
            if low in seen:
                continue
            seen.add(low)
            deduped.append(cleaned)
        if not deduped:
            return []

        results: list[dict[str, Any]] = []
        step = max(1, min(int(batch_size), 10000))
        for idx in range(0, len(deduped), step):
            chunk = deduped[idx : idx + step]
            body: dict[str, Any] = {
                "keywords": chunk,
                "includeAdultKeywords": bool(include_adult),
                "keywordPlanNetwork": network.upper(),
            }
            if geo_constants:
                body["geoTargetConstants"] = list(geo_constants)
            if lang_constant:
                body["language"] = lang_constant

            resp = self._post("generateKeywordHistoricalMetrics", body)
            for row in resp.get("results") or []:
                text = str(row.get("text") or "").strip()
                if not text:
                    continue
                results.append(
                    normalize_keyword_metric(
                        text=text,
                        metrics=row.get("keywordMetrics"),
                        close_variants=row.get("closeVariants"),
                    )
                )
        return results


# ──────────────────────────────────────────────
# High-Level Operations (Cache-Aware)
# ──────────────────────────────────────────────

def fetch_keyword_ideas(
    client: GoogleAdsKeywordClient,
    *,
    seeds: list[str] | None = None,
    url: str | None = None,
    site: str | None = None,
    geo: str = "US",
    lang: str = "en",
    network: str = "GOOGLE_SEARCH",
    limit: int = 200,
    cache: KeywordCache | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    geo_consts = resolve_geo_constants(geo)
    lang_const = resolve_lang_constant(lang)
    clean_seeds = [s.strip() for s in (seeds or []) if s and s.strip()][:MAX_IDEAS_SEEDS]

    cache_hit = False
    ck = KeywordCache.ideas_key(clean_seeds, url, site, geo_consts, lang_const, network, limit)
    items: list[dict[str, Any]] | None = None
    if cache is not None and use_cache:
        items = cache.get_ideas(ck)
        if items is not None:
            cache_hit = True

    if items is None:
        items = client.generate_keyword_ideas(
            seeds=clean_seeds,
            url=url,
            site=site,
            geo_constants=geo_consts,
            lang_constant=lang_const,
            network=network,
            limit=limit,
        )
        if cache is not None:
            cache.put_ideas(ck, items)
            cache.put_metrics(items, geo_consts, lang_const, network)

    vols = [int(r.get("avgMonthlySearches") or 0) for r in items]
    return {
        "fetchedAt": dt.date.today().isoformat(),
        "source": "google_ads_keyword_planner",
        "apiVersion": client.api_version,
        "seeds": clean_seeds,
        "url": url or None,
        "site": site or None,
        "geo": geo,
        "geoTargetConstants": geo_consts,
        "lang": lang,
        "languageConstant": lang_const,
        "network": network.upper(),
        "cacheHit": cache_hit,
        "precision": classify_volume_precision(vols),
        "totalIdeas": len(items),
        "keywords": items,
    }


def fetch_keyword_metrics(
    client: GoogleAdsKeywordClient,
    keywords: list[str],
    *,
    geo: str = "US",
    lang: str = "en",
    network: str = "GOOGLE_SEARCH",
    cache: KeywordCache | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch historical metrics with per-keyword SQLite cache lookup."""
    geo_consts = resolve_geo_constants(geo)
    lang_const = resolve_lang_constant(lang)

    ordered_unique: list[str] = []
    seen: set[str] = set()
    for kw in keywords:
        cleaned = " ".join(str(kw or "").strip().split())
        if not cleaned:
            continue
        norm = cleaned.lower()
        if norm in seen:
            continue
        seen.add(norm)
        ordered_unique.append(cleaned)

    cached_map: dict[str, dict[str, Any]] = {}
    if cache is not None and use_cache:
        cached_map = cache.get_metrics(ordered_unique, geo_consts, lang_const, network)

    missing = [kw for kw in ordered_unique if kw.lower() not in cached_map]
    fetched_map: dict[str, dict[str, Any]] = {}
    if missing:
        fresh_items = client.generate_historical_metrics(
            missing,
            geo_constants=geo_consts,
            lang_constant=lang_const,
            network=network,
        )
        if cache is not None and fresh_items:
            cache.put_metrics(fresh_items, geo_consts, lang_const, network)
        for item in fresh_items:
            norm_text = " ".join(str(item.get("keyword") or "").lower().split())
            if norm_text:
                fetched_map[norm_text] = item
            for cv in item.get("closeVariants") or []:
                norm_cv = " ".join(str(cv).lower().split())
                if norm_cv and norm_cv not in fetched_map:
                    fetched_map[norm_cv] = item

    resolved: list[dict[str, Any]] = []
    matched_count = 0
    for kw in ordered_unique:
        norm = kw.lower()
        hit = cached_map.get(norm) or fetched_map.get(norm)
        if hit is not None:
            matched_count += 1
            entry = dict(hit)
            entry["inputKeyword"] = kw
            entry["cached"] = norm in cached_map
            resolved.append(entry)
        else:
            resolved.append({
                "inputKeyword": kw,
                "keyword": kw,
                "avgMonthlySearches": 0,
                "competition": "UNSPECIFIED",
                "competitionIndex": None,
                "cpcLowUsd": None,
                "cpcHighUsd": None,
                "cpcMidUsd": None,
                "latestMonth": None,
                "latestMonthSearches": None,
                "recent3mAvg": None,
                "prev3mAvg": None,
                "trend3mPct": None,
                "trend12mPct": None,
                "monthlySearchVolumes": [],
                "precision": "unknown",
                "closeVariants": [],
                "cached": False,
                "noData": True,
            })

    vols = [int(r.get("avgMonthlySearches") or 0) for r in resolved]
    return {
        "fetchedAt": dt.date.today().isoformat(),
        "source": "google_ads_historical_metrics",
        "apiVersion": client.api_version,
        "geo": geo,
        "lang": lang,
        "network": network.upper(),
        "requestedCount": len(ordered_unique),
        "cacheHits": len(cached_map),
        "apiQueried": len(missing),
        "matchedCount": matched_count,
        "precision": classify_volume_precision(vols),
        "keywords": resolved,
    }


# ──────────────────────────────────────────────
# Clustering, Gate 6 Draft, and GSC Enrichment
# ──────────────────────────────────────────────

def cluster_keywords(
    records: list[dict[str, Any]],
    seed: str,
    top_clusters: int = 12,
) -> list[dict[str, Any]]:
    """Group keywords by dominant non-seed modifier token (mirrors similarweb_keywords.py)."""
    seed_tokens = set(re.findall(r"[a-z0-9]+", str(seed or "").lower()))
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"modifier": "", "totalVolume": 0, "count": 0, "minComp": 999, "maxCpc": 0.0, "topKeywords": []}
    )
    for rec in records:
        kw = str(rec.get("keyword") or "").strip()
        if not kw:
            continue
        vol = int(rec.get("avgMonthlySearches") or 0)
        comp = rec.get("competitionIndex")
        cpc = float(rec.get("cpcHighUsd") or rec.get("cpcLowUsd") or 0.0)
        tokens = [t for t in re.findall(r"[a-z0-9]+", kw.lower()) if t not in seed_tokens and t not in STOPWORDS]
        mod = tokens[0] if tokens else "(seed-exact)"
        b = buckets[mod]
        b["modifier"] = mod
        b["totalVolume"] += vol
        b["count"] += 1
        if isinstance(comp, (int, float)) and comp < b["minComp"]:
            b["minComp"] = int(comp)
        if cpc > b["maxCpc"]:
            b["maxCpc"] = round(cpc, 2)
        if len(b["topKeywords"]) < 5:
            b["topKeywords"].append({
                "keyword": kw,
                "volume": vol,
                "competitionIndex": comp,
                "cpcHighUsd": rec.get("cpcHighUsd"),
            })
    ranked = sorted(buckets.values(), key=lambda x: x["totalVolume"], reverse=True)
    for item in ranked:
        if item["minComp"] == 999:
            item["minComp"] = None
    return ranked[:top_clusters]


def build_gate_keywords_draft(payload: dict[str, Any], top_clusters: int = 8) -> dict[str, Any]:
    """Generate a starter `seo-gate-keywords.json` draft compatible with `seo_gate.py` Gate 6."""
    kws = payload.get("keywords") or []
    seeds = payload.get("seeds") or []
    primary_seed = (
        seeds[0]
        if seeds
        else (kws[0].get("keyword", "site") if kws else "site")
    )
    clusters = cluster_keywords(kws, seed=primary_seed, top_clusters=top_clusters)
    pages: dict[str, Any] = {
        "/": {
            "primary": primary_seed.lower(),
            "synonyms": [
                str(r["keyword"]).lower()
                for r in kws[:6]
                if r.get("keyword") and str(r["keyword"]).lower() != primary_seed.lower()
            ][:4],
            "protect_tdh": False,
        }
    }
    for c in clusters:
        mod = c["modifier"]
        if mod == "(seed-exact)":
            continue
        top_kws = [k["keyword"].lower() for k in c["topKeywords"]]
        if not top_kws:
            continue
        pages[f"/{slugify_seed(mod)}/"] = {
            "primary": top_kws[0],
            "synonyms": top_kws[1:5] if len(top_kws) > 1 else [mod],
        }
    return {
        "schema_version": 1,
        "description": (
            f"Draft Gate 6 keyword map generated from Google Ads Keyword Planner "
            f"({payload.get('fetchedAt', '')}, geo={payload.get('geo', '')}). Review routes before using."
        ),
        "pages": pages,
    }


def find_latest_gsc_archive(repo_dir: Path) -> Path:
    arch = repo_dir / "reports" / "archive"
    if not arch.is_dir():
        raise AdsKeywordError(f"未找到归档目录: {arch}")
    dates: list[str] = []
    for child in arch.iterdir():
        if child.is_dir() and DATE_DIR_RE.match(child.name) and (child / "gsc.json").is_file():
            dates.append(child.name)
    if not dates:
        raise AdsKeywordError(f"归档目录中未找到任何 gsc.json: {arch}")
    dates.sort()
    return arch / dates[-1] / "gsc.json"


def load_gsc_query_aggregates(gsc_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Aggregate GSC rows from either seo-infra `gsc.json` or seo-project `queries_*.json`."""
    if not gsc_path.is_file():
        raise AdsKeywordError(f"未找到 GSC JSON 文件: {gsc_path}")
    raw = json.loads(gsc_path.read_text(encoding="utf-8"))
    rows = raw.get("rows") if isinstance(raw.get("rows"), list) else raw.get("data")
    if not isinstance(rows, list):
        raise AdsKeywordError(f"GSC JSON 格式无法识别（缺少 rows/data 列表）: {gsc_path}")

    agg: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        query = str(row.get("query") or ((row.get("keys") or [""])[0])).strip()
        if not query:
            continue
        page = str(row.get("page") or ((row.get("keys") or ["", ""])[1] if len(row.get("keys") or []) > 1 else "")).strip()
        clicks = float(row.get("clicks") or 0)
        impr = float(row.get("impressions") or 0)
        pos = float(row.get("position") or 0)

        norm = " ".join(query.lower().split())
        entry = agg.get(norm)
        if entry is None:
            agg[norm] = {
                "query": query,
                "clicks": clicks,
                "impressions": impr,
                "pos_weighted": pos * max(impr, 1.0),
                "weight_sum": max(impr, 1.0),
                "pages": {page: impr} if page else {},
            }
        else:
            entry["clicks"] += clicks
            entry["impressions"] += impr
            entry["pos_weighted"] += pos * max(impr, 1.0)
            entry["weight_sum"] += max(impr, 1.0)
            if page:
                entry["pages"][page] = entry["pages"].get(page, 0.0) + impr

    result: dict[str, dict[str, Any]] = {}
    for norm, e in agg.items():
        impr = e["impressions"]
        clicks = e["clicks"]
        pos = round(e["pos_weighted"] / e["weight_sum"], 1) if e["weight_sum"] > 0 else 0.0
        ctr_pct = round((clicks / impr) * 100.0, 2) if impr > 0 else 0.0
        primary_page = ""
        if e["pages"]:
            primary_page = max(e["pages"].items(), key=lambda kv: kv[1])[0]
        result[norm] = {
            "query": e["query"],
            "clicks": int(round(clicks)),
            "impressions": int(round(impr)),
            "ctrPct": ctr_pct,
            "position": pos,
            "page": primary_page,
        }

    meta = {
        "property": raw.get("property") or raw.get("site_url") or "",
        "dateRange": raw.get("date_range") or {
            "start": raw.get("start_date", ""),
            "end": raw.get("end_date", ""),
        },
        "sourceFile": str(gsc_path),
        "totalUniqueQueries": len(result),
    }
    return result, meta


def _opportunity_score(volume: int, position: float, cpc_mid: float | None, impressions: int) -> float:
    """Rank Striking Distance SEO opportunities by demand ceiling × ranking headroom × commercial value."""
    base_demand = float(volume) if volume > 0 else float(impressions) * 2.0
    if 4.0 <= position <= 10.0:
        pos_weight = 1.35  # Fastest ROI: already page 1, push to top 3
    elif 10.0 < position <= 20.0:
        pos_weight = 1.0
    elif position < 4.0:
        pos_weight = 0.45
    else:
        pos_weight = 0.6
    cpc_bonus = 1.0 + min(float(cpc_mid or 0.0), 5.0) * 0.15
    return round(base_demand * pos_weight * cpc_bonus, 1)


def enrich_gsc_opportunities(
    client: GoogleAdsKeywordClient,
    gsc_path: Path,
    *,
    min_pos: float = 4.0,
    max_pos: float = 20.0,
    min_impressions: int = 20,
    top_n: int = 50,
    expand_top: int = 0,
    geo: str = "US",
    lang: str = "en",
    auto_lang: bool = False,
    network: str = "GOOGLE_SEARCH",
    cache: KeywordCache | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Cross-reference GSC Striking Distance queries with Google Ads exact monthly volume & CPC."""
    all_queries, meta = load_gsc_query_aggregates(gsc_path)
    candidates = [
        q
        for q in all_queries.values()
        if min_pos <= q["position"] <= max_pos and q["impressions"] >= min_impressions
    ]
    candidates.sort(key=lambda x: (x["impressions"], x["clicks"]), reverse=True)
    selected = candidates[: max(1, int(top_n))]

    # Group candidates by target language (single lang unless auto_lang=True)
    grouped_queries: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in selected:
        q_lang = detect_locale_from_url(q["page"], fallback=lang) if auto_lang else lang
        grouped_queries[q_lang].append(q)

    by_lang_kw: dict[tuple[str, str], dict[str, Any]] = {}
    total_cache_hits = 0
    total_api_queried = 0
    precisions: list[str] = []
    langs_queried: list[str] = []

    for q_lang, grp in grouped_queries.items():
        langs_queried.append(q_lang)
        metrics_resp = fetch_keyword_metrics(
            client,
            [q["query"] for q in grp],
            geo=geo,
            lang=q_lang,
            network=network,
            cache=cache,
            use_cache=use_cache,
        )
        total_cache_hits += int(metrics_resp.get("cacheHits") or 0)
        total_api_queried += int(metrics_resp.get("apiQueried") or 0)
        precisions.append(str(metrics_resp.get("precision") or "unknown"))
        for item in metrics_resp["keywords"]:
            kw_key = str(item.get("inputKeyword") or item.get("keyword") or "").lower()
            if kw_key:
                by_lang_kw[(q_lang, kw_key)] = item

    if "exact" in precisions:
        merged_precision = "exact"
    elif "bucketed" in precisions:
        merged_precision = "bucketed"
    else:
        merged_precision = "unknown"

    enriched_rows: list[dict[str, Any]] = []
    for q in selected:
        q_lang = detect_locale_from_url(q["page"], fallback=lang) if auto_lang else lang
        m = by_lang_kw.get((q_lang, q["query"].lower()), {})
        vol = int(m.get("avgMonthlySearches") or 0)
        cpc_mid = m.get("cpcMidUsd")
        pos = float(q["position"])
        if 4.0 <= pos <= 10.0:
            action = "优化 Title/H1/FAQ 冲前 3"
        elif 10.0 < pos <= 20.0:
            action = "补强正文/内链冲首页"
        elif pos < 4.0:
            action = "已排前 3（稳排名提 CTR）"
        else:
            action = "评估独立落地页"

        enriched_rows.append({
            "query": q["query"],
            "page": q["page"],
            "queryLang": q_lang,
            "gscClicks": q["clicks"],
            "gscImpressions": q["impressions"],
            "gscCtrPct": q["ctrPct"],
            "gscPosition": pos,
            "avgMonthlySearches": vol,
            "competition": m.get("competition", "UNSPECIFIED"),
            "competitionIndex": m.get("competitionIndex"),
            "cpcLowUsd": m.get("cpcLowUsd"),
            "cpcHighUsd": m.get("cpcHighUsd"),
            "cpcMidUsd": cpc_mid,
            "trend3mPct": m.get("trend3mPct"),
            "trend12mPct": m.get("trend12mPct"),
            "opportunityScore": _opportunity_score(vol, pos, cpc_mid, q["impressions"]),
            "recommendedAction": action,
        })

    enriched_rows.sort(
        key=lambda r: (r["opportunityScore"], r["avgMonthlySearches"], r["gscImpressions"]),
        reverse=True,
    )

    content_gaps: list[dict[str, Any]] = []
    if expand_top > 0 and enriched_rows:
        existing_set = set(all_queries.keys())
        seen_gap_keys: set[tuple[str, str]] = set()
        if auto_lang:
            # Expand up to expand_top seeds per language for top 3 languages by best opportunityScore
            lang_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in enriched_rows:
                if len(row["query"]) <= 80:
                    lang_buckets[row["queryLang"]].append(row)
            ranked_langs = sorted(
                lang_buckets.keys(),
                key=lambda lg: (
                    max(r["opportunityScore"] for r in lang_buckets[lg]),
                    sum(r["gscImpressions"] for r in lang_buckets[lg]),
                ),
                reverse=True,
            )[:3]
            expand_plan = [
                (lg, [r["query"] for r in lang_buckets[lg][: min(int(expand_top), MAX_IDEAS_SEEDS)]])
                for lg in ranked_langs
            ]
        else:
            seeds = [r["query"] for r in enriched_rows if len(r["query"]) <= 80][: min(int(expand_top), MAX_IDEAS_SEEDS)]
            expand_plan = [(lang, seeds)] if seeds else []

        for grp_lang, seed_kws in expand_plan:
            if not seed_kws:
                continue
            ideas_resp = fetch_keyword_ideas(
                client,
                seeds=seed_kws,
                geo=geo,
                lang=grp_lang,
                network=network,
                limit=100,
                cache=cache,
                use_cache=use_cache,
            )
            for item in ideas_resp["keywords"]:
                norm = " ".join(str(item.get("keyword") or "").lower().split())
                if not norm or norm in existing_set or (grp_lang, norm) in seen_gap_keys:
                    continue
                if int(item.get("avgMonthlySearches") or 0) <= 0:
                    continue
                seen_gap_keys.add((grp_lang, norm))
                gap_row = dict(item)
                gap_row["queryLang"] = grp_lang
                content_gaps.append(gap_row)
        content_gaps.sort(
            key=lambda r: (int(r.get("avgMonthlySearches") or 0), float(r.get("cpcMidUsd") or 0.0)),
            reverse=True,
        )
        content_gaps = content_gaps[:30]

    return {
        "fetchedAt": dt.date.today().isoformat(),
        "source": "gsc_x_google_ads",
        "gscMeta": meta,
        "filters": {
            "minPosition": min_pos,
            "maxPosition": max_pos,
            "minImpressions": min_impressions,
            "topN": top_n,
        },
        "geo": geo,
        "lang": lang,
        "autoLang": bool(auto_lang),
        "langsQueried": langs_queried,
        "precision": merged_precision,
        "cacheHits": total_cache_hits,
        "apiQueried": total_api_queried,
        "totalMatchedCandidates": len(candidates),
        "enrichedCount": len(enriched_rows),
        "opportunities": enriched_rows,
        "contentGaps": content_gaps,
    }


# ──────────────────────────────────────────────
# Rendering & File Export
# ──────────────────────────────────────────────

def _fmt_cpc(low: float | None, high: float | None) -> str:
    if low is None and high is None:
        return "—"
    if low is not None and high is not None:
        return f"${low:.2f}~${high:.2f}"
    val = low if low is not None else high
    return f"${val:.2f}"


def _fmt_trend(val: float | None) -> str:
    if val is None:
        return "—"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.1f}%"


def _short_path(url: str) -> str:
    if not url:
        return "—"
    if "://" in url:
        short = "/" + "/".join(url.split("/")[3:])
        return short or "/"
    return url


def write_keywords_csv(csv_path: Path, rows: list[dict[str, Any]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            flat = dict(row)
            if isinstance(flat.get("closeVariants"), list):
                flat["closeVariants"] = "; ".join(str(x) for x in flat["closeVariants"])
            writer.writerow({col: flat.get(col, "") if flat.get(col) is not None else "" for col in CSV_COLUMNS})


def format_ideas_markdown(payload: dict[str, Any], max_comp: int = 40) -> str:
    kws = payload.get("keywords") or []
    seed_label = ", ".join(payload.get("seeds") or []) or payload.get("url") or payload.get("site") or "unknown"
    lines = [
        f"# Google Ads Keyword Planner Report: `{seed_label}`",
        "",
        f"- **Date**: `{payload.get('fetchedAt')}` | **Geo**: `{payload.get('geo')}` | **Lang**: `{payload.get('lang')}` | **API**: `{payload.get('apiVersion')}` | **Precision**: `{payload.get('precision')}` | **Cache Hit**: `{payload.get('cacheHit')}`",
        f"- **Total Ideas**: `{len(kws)}`",
        "",
        "## Top 20 Keywords by Monthly Volume",
        "",
        "| # | Keyword | Avg/mo | Comp | CPC (Low~High) | 3m Trend | 12m Trend |",
        "|---:|---|---:|---:|---|---:|---:|",
    ]
    for i, r in enumerate(kws[:20], 1):
        comp_s = f"{r.get('competition', '—')}({r['competitionIndex']})" if r.get("competitionIndex") is not None else str(r.get("competition", "—"))
        lines.append(
            f"| {i} | `{r['keyword']}` | {int(r.get('avgMonthlySearches') or 0):,} | {comp_s} "
            f"| {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} | {_fmt_trend(r.get('trend3mPct'))} | {_fmt_trend(r.get('trend12mPct'))} |"
        )

    low_comp = [
        r for r in kws
        if isinstance(r.get("competitionIndex"), int)
        and r["competitionIndex"] <= max_comp
        and int(r.get("avgMonthlySearches") or 0) > 0
    ]
    if low_comp:
        lines += [
            "",
            f"## Low-Competition Opportunities (`competitionIndex <= {max_comp}`, Top 15)",
            "",
            "| Keyword | Avg/mo | CompIdx | CPC | 3m Trend |",
            "|---|---:|---:|---|---:|",
        ]
        for r in low_comp[:15]:
            lines.append(
                f"| `{r['keyword']}` | {int(r['avgMonthlySearches']):,} | {r['competitionIndex']} "
                f"| {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} | {_fmt_trend(r.get('trend3mPct'))} |"
            )

    rising = sorted(
        [r for r in kws if isinstance(r.get("trend3mPct"), (int, float)) and r["trend3mPct"] >= 15.0 and int(r.get("avgMonthlySearches") or 0) >= 100],
        key=lambda r: (r["trend3mPct"], r["avgMonthlySearches"]),
        reverse=True,
    )
    if rising:
        lines += [
            "",
            "## Rising Keywords (3m Trend >= +15%, Top 10)",
            "",
            "| Keyword | Avg/mo | Latest Mo | 3m Trend | CPC |",
            "|---|---:|---:|---:|---|",
        ]
        for r in rising[:10]:
            lines.append(
                f"| `{r['keyword']}` | {int(r['avgMonthlySearches']):,} | {int(r.get('latestMonthSearches') or 0):,} "
                f"| {_fmt_trend(r.get('trend3mPct'))} | {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} |"
            )

    primary_seed = (payload.get("seeds") or [seed_label])[0]
    clusters = cluster_keywords(kws, seed=primary_seed, top_clusters=10)
    if clusters:
        lines += [
            "",
            "## Top 10 Topic Clusters (by Modifier)",
            "",
            "| Modifier | Sum Avg/mo | Count | Min CompIdx | Max CPC | Sample Keywords |",
            "|---|---:|---:|---:|---:|---|",
        ]
        for c in clusters:
            samples = ", ".join(f"`{k['keyword']}`" for k in c["topKeywords"][:3])
            min_c = "—" if c["minComp"] is None else str(c["minComp"])
            max_cpc = f"${c['maxCpc']:.2f}" if c["maxCpc"] > 0 else "—"
            lines.append(f"| `{c['modifier']}` | {c['totalVolume']:,} | {c['count']} | {min_c} | {max_cpc} | {samples} |")

    return "\n".join(lines) + "\n"


def format_metrics_markdown(payload: dict[str, Any]) -> str:
    rows = payload.get("keywords") or []
    lines = [
        "# Google Ads Historical Keyword Metrics",
        "",
        f"- **Date**: `{payload.get('fetchedAt')}` | **Geo**: `{payload.get('geo')}` | **Lang**: `{payload.get('lang')}` | **Precision**: `{payload.get('precision')}`",
        f"- **Requested**: `{payload.get('requestedCount')}` | **Cache Hits**: `{payload.get('cacheHits')}` | **API Queried**: `{payload.get('apiQueried')}`",
        "",
        "| Keyword | Avg/mo | Latest Mo | Comp | CPC (Low~High) | 3m Trend | 12m Trend |",
        "|---|---:|---:|---:|---|---:|---:|",
    ]
    for r in rows:
        comp_s = f"{r.get('competition', '—')}({r['competitionIndex']})" if r.get("competitionIndex") is not None else str(r.get("competition", "—"))
        latest_s = f"{int(r['latestMonthSearches']):,}" if r.get("latestMonthSearches") is not None else "—"
        lines.append(
            f"| `{r.get('inputKeyword') or r.get('keyword')}` | {int(r.get('avgMonthlySearches') or 0):,} "
            f"| {latest_s} | {comp_s} | {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} "
            f"| {_fmt_trend(r.get('trend3mPct'))} | {_fmt_trend(r.get('trend12mPct'))} |"
        )
    return "\n".join(lines) + "\n"


def format_enrich_gsc_markdown(payload: dict[str, Any]) -> str:
    meta = payload.get("gscMeta") or {}
    flt = payload.get("filters") or {}
    opps = payload.get("opportunities") or []
    gaps = payload.get("contentGaps") or []
    dr = meta.get("dateRange") or {}
    prop = meta.get("property") or Path(str(meta.get("sourceFile") or "gsc.json")).name
    auto_lang = bool(payload.get("autoLang"))
    lang_label = (
        f"auto({','.join(payload.get('langsQueried') or [str(payload.get('lang') or '')])})"
        if auto_lang
        else str(payload.get("lang") or "")
    )

    lines = [
        f"# GSC × Google Ads SEO Opportunity Brief: `{prop}`",
        "",
        f"- **GSC Period**: `{dr.get('start', '?')} → {dr.get('end', '?')}` | **Geo/Lang**: `{payload.get('geo')}/{lang_label}` | **Precision**: `{payload.get('precision')}`",
        f"- **Filter**: Pos `{flt.get('minPosition')}–{flt.get('maxPosition')}`, Impr ≥ `{flt.get('minImpressions')}` | **Matched**: `{payload.get('totalMatchedCandidates')}` → Enriched `{payload.get('enrichedCount')}` (Cache Hits `{payload.get('cacheHits')}`, API `{payload.get('apiQueried')}`)",
        "",
        "## Prioritized Striking Distance Opportunities",
        "",
    ]
    if auto_lang:
        lines += [
            "| # | Query | Page | Lang | Pos | GSC Impr (Clicks) | Ads Avg/mo | CPC | 3m Trend | 建议动作 |",
            "|---:|---|---|---|---:|---:|---:|---|---:|---|",
        ]
        for i, r in enumerate(opps[:30], 1):
            lines.append(
                f"| {i} | `{r['query']}` | `{_short_path(r['page'])}` | `{r.get('queryLang', '')}` | {r['gscPosition']:.1f} "
                f"| {r['gscImpressions']:,} ({r['gscClicks']:,}) | **{r['avgMonthlySearches']:,}** "
                f"| {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} | {_fmt_trend(r.get('trend3mPct'))} | {r['recommendedAction']} |"
            )
    else:
        lines += [
            "| # | Query | Page | Pos | GSC Impr (Clicks) | Ads Avg/mo | CPC | 3m Trend | 建议动作 |",
            "|---:|---|---|---:|---:|---:|---|---:|---|",
        ]
        for i, r in enumerate(opps[:30], 1):
            lines.append(
                f"| {i} | `{r['query']}` | `{_short_path(r['page'])}` | {r['gscPosition']:.1f} "
                f"| {r['gscImpressions']:,} ({r['gscClicks']:,}) | **{r['avgMonthlySearches']:,}** "
                f"| {_fmt_cpc(r.get('cpcLowUsd'), r.get('cpcHighUsd'))} | {_fmt_trend(r.get('trend3mPct'))} | {r['recommendedAction']} |"
            )

    if gaps:
        lines += [
            "",
            f"## Missing Related Keywords (Content Gaps Not in GSC, Top {min(len(gaps), 20)})",
            "",
        ]
        if auto_lang:
            lines += [
                "| Keyword | Lang | Ads Avg/mo | CompIdx | CPC | 3m Trend |",
                "|---|---|---:|---:|---|---:|",
            ]
            for g in gaps[:20]:
                ci = "—" if g.get("competitionIndex") is None else str(g["competitionIndex"])
                lines.append(
                    f"| `{g['keyword']}` | `{g.get('queryLang', '')}` | {int(g.get('avgMonthlySearches') or 0):,} | {ci} "
                    f"| {_fmt_cpc(g.get('cpcLowUsd'), g.get('cpcHighUsd'))} | {_fmt_trend(g.get('trend3mPct'))} |"
                )
        else:
            lines += [
                "| Keyword | Ads Avg/mo | CompIdx | CPC | 3m Trend |",
                "|---|---:|---:|---|---:|",
            ]
            for g in gaps[:20]:
                ci = "—" if g.get("competitionIndex") is None else str(g["competitionIndex"])
                lines.append(
                    f"| `{g['keyword']}` | {int(g.get('avgMonthlySearches') or 0):,} | {ci} "
                    f"| {_fmt_cpc(g.get('cpcLowUsd'), g.get('cpcHighUsd'))} | {_fmt_trend(g.get('trend3mPct'))} |"
                )
    return "\n".join(lines) + "\n"


# ──────────────────────────────────────────────
# CLI Wiring
# ──────────────────────────────────────────────

def _build_client_from_args(args: argparse.Namespace) -> tuple[GoogleAdsKeywordClient, dict[str, Any]]:
    cfg = resolve_ads_config(
        config_path=getattr(args, "config", None),
        customer_id=getattr(args, "customer_id", None),
        login_customer_id=getattr(args, "login_customer_id", None),
        token_file=getattr(args, "token_file", None),
        api_version=getattr(args, "api_version", None),
        send_dev_token=bool(getattr(args, "send_dev_token", False)),
    )
    if not cfg["customer_id"]:
        raise AdsKeywordError(
            "未配置 Google Ads customer_id。请传 --customer-id，或配置 ~/.config/site-ops/google-ads.json（参考 google-ads.example.json）。"
        )
    token = load_access_token(cfg["token_file"], no_proxy=bool(getattr(args, "no_proxy", False)))
    client = GoogleAdsKeywordClient(
        customer_id=cfg["customer_id"],
        access_token=token,
        login_customer_id=cfg["login_customer_id"],
        developer_token=cfg["developer_token"],
        api_version=cfg["api_version"],
        min_interval_sec=float(getattr(args, "min_interval", DEFAULT_MIN_INTERVAL_SEC)),
        proxy=cfg["proxy"],
        no_proxy=bool(getattr(args, "no_proxy", False)),
    )
    return client, cfg


def _make_cache_from_args(args: argparse.Namespace) -> KeywordCache | None:
    ttl = int(getattr(args, "cache_ttl_days", DEFAULT_CACHE_TTL_DAYS))
    cache_path = getattr(args, "cache_file", None) or DEFAULT_CACHE_PATH
    return KeywordCache(path=cache_path, ttl_days=ttl)


def _read_keywords_from_file(path: Path) -> list[str]:
    if not path.is_file():
        raise AdsKeywordError(f"关键词文件不存在: {path}")
    if path.suffix.lower() == ".csv":
        kws: list[str] = []
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                val = (
                    row.get("keyword")
                    or row.get("Keyword")
                    or row.get("query")
                    or row.get("Query")
                    or (next(iter(row.values())) if row else "")
                )
                if val and str(val).strip():
                    kws.append(str(val).strip())
        return kws
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]


def _add_common_api_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default=None, help="Google Ads config JSON (default ~/.config/site-ops/google-ads.json or ./config.json)")
    p.add_argument("--customer-id", default=None, help="Google Ads customer ID (e.g. 123-456-7890)")
    p.add_argument("--login-customer-id", default=None, help="Optional MCC login-customer-id")
    p.add_argument("--token-file", default=None, help="OAuth authorized_user token JSON (e.g. token_ads.json)")
    p.add_argument("--api-version", default=None, help=f"Google Ads API version (default {DEFAULT_API_VERSION})")
    p.add_argument("--send-dev-token", action="store_true", help="Send legacy developer-token header if configured")
    p.add_argument("--geo", default=None, help="Geo target preset or ID (e.g. US, GB, US,GB, 2840, ALL)")
    p.add_argument("--lang", default=None, help="Language preset or ID (e.g. en, zh-CN, 1000, ALL)")
    p.add_argument("--network", default="GOOGLE_SEARCH", choices=["GOOGLE_SEARCH", "GOOGLE_SEARCH_AND_PARTNERS"])
    p.add_argument("--cache-file", default=None, help=f"SQLite cache path (default {DEFAULT_CACHE_PATH})")
    p.add_argument("--cache-ttl-days", type=int, default=DEFAULT_CACHE_TTL_DAYS, help="Cache TTL in days (default 30)")
    p.add_argument("--no-cache", action="store_true", help="Bypass cache reads (fresh API fetch)")
    p.add_argument("--min-interval", type=float, default=DEFAULT_MIN_INTERVAL_SEC, help="Min seconds between API requests (default 1.1)")
    p.add_argument("--no-proxy", action="store_true", help="Ignore HTTP(S)_PROXY env vars")


def cmd_ideas(args: argparse.Namespace) -> int:
    client, cfg = _build_client_from_args(args)
    cache = _make_cache_from_args(args)
    seeds: list[str] = list(args.seeds or [])
    if args.seed:
        seeds.extend(s.strip() for s in args.seed.split(",") if s.strip())

    geo = args.geo if args.geo is not None else cfg["default_geo"]
    lang = args.lang if args.lang is not None else cfg["default_lang"]
    payload = fetch_keyword_ideas(
        client,
        seeds=seeds,
        url=args.url,
        site=args.site,
        geo=geo,
        lang=lang,
        network=args.network,
        limit=args.limit,
        cache=cache,
        use_cache=not args.no_cache,
    )

    saved_paths: dict[str, str] = {}
    if not args.no_save and args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        seed_slug = slugify_seed(seeds[0] if seeds else (args.site or args.url or "ideas"))
        prefix = args.prefix or f"{seed_slug}-ads-keywords-{payload['fetchedAt'][:7]}"
        json_path = out_dir / f"{prefix}.json"
        csv_path = out_dir / f"{prefix}.csv"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        write_keywords_csv(csv_path, payload["keywords"])
        saved_paths = {"jsonPath": str(json_path), "csvPath": str(csv_path)}

    if args.emit_gate_draft:
        draft = build_gate_keywords_draft(payload)
        draft_path = Path(args.emit_gate_draft)
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        saved_paths["gateDraftPath"] = str(draft_path)

    if args.format == "json":
        out = dict(payload)
        if saved_paths:
            out["saved"] = saved_paths
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(format_ideas_markdown(payload, max_comp=args.max_comp))
        for k, v in saved_paths.items():
            print(f"Saved {k}: {v}")
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    client, cfg = _build_client_from_args(args)
    cache = _make_cache_from_args(args)

    kws: list[str] = list(args.positional_keywords or [])
    if args.keywords:
        kws.extend(s.strip() for s in args.keywords.split(",") if s.strip())
    if args.file:
        kws.extend(_read_keywords_from_file(Path(args.file)))
    if not kws:
        raise AdsKeywordError("请提供至少一个关键词（位置参数、--keywords 或 --file）。")

    geo = args.geo if args.geo is not None else cfg["default_geo"]
    lang = args.lang if args.lang is not None else cfg["default_lang"]
    payload = fetch_keyword_metrics(
        client,
        kws,
        geo=geo,
        lang=lang,
        network=args.network,
        cache=cache,
        use_cache=not args.no_cache,
    )

    if args.sort == "volume":
        payload["keywords"].sort(key=lambda r: int(r.get("avgMonthlySearches") or 0), reverse=True)
    elif args.sort == "cpc":
        payload["keywords"].sort(key=lambda r: float(r.get("cpcMidUsd") or 0.0), reverse=True)
    elif args.sort == "trend":
        payload["keywords"].sort(key=lambda r: float(r.get("trend3mPct") if r.get("trend3mPct") is not None else -9999.0), reverse=True)
    elif args.sort == "competition":
        payload["keywords"].sort(key=lambda r: int(r.get("competitionIndex") if r.get("competitionIndex") is not None else 999))

    if args.out_json:
        p = Path(args.out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_csv:
        write_keywords_csv(Path(args.out_csv), payload["keywords"])

    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_metrics_markdown(payload))
    return 0


def cmd_enrich_gsc(args: argparse.Namespace) -> int:
    client, cfg = _build_client_from_args(args)
    cache = _make_cache_from_args(args)

    if args.gsc:
        gsc_path = Path(args.gsc).expanduser()
    elif args.repo:
        gsc_path = find_latest_gsc_archive(Path(args.repo).expanduser())
    else:
        raise AdsKeywordError("请提供 --gsc <gsc.json> 或 --repo <site_repo_path>。")

    auto_lang = bool(getattr(args, "auto_lang", False))
    if args.geo is not None:
        geo = args.geo
    elif auto_lang:
        geo = "ALL"
    else:
        geo = cfg["default_geo"]
    lang = args.lang if args.lang is not None else cfg["default_lang"]
    payload = enrich_gsc_opportunities(
        client,
        gsc_path,
        min_pos=args.min_pos,
        max_pos=args.max_pos,
        min_impressions=args.min_impressions,
        top_n=args.top,
        expand_top=args.expand_top,
        geo=geo,
        lang=lang,
        auto_lang=auto_lang,
        network=args.network,
        cache=cache,
        use_cache=not args.no_cache,
    )

    md_text = format_enrich_gsc_markdown(payload)
    if args.out_json:
        p = Path(args.out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_md:
        p = Path(args.out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md_text, encoding="utf-8")

    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(md_text)
    return 0


def cmd_cache_stats(args: argparse.Namespace) -> int:
    cache = KeywordCache(path=args.cache_file or DEFAULT_CACHE_PATH, ttl_days=args.cache_ttl_days)
    out = cache.stats()
    if args.prune:
        out["pruned"] = cache.prune()
        out["afterPrune"] = cache.stats()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="google_ads_keywords.py",
        description="On-demand Google Ads Keyword Planner API (REST v26) with 30-day cache & 1 QPS rate limit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # ideas
    p_ideas = sub.add_parser("ideas", help="Expand seed keywords / URL / domain via generateKeywordIdeas")
    p_ideas.add_argument("seeds", nargs="*", help="Positional seed keywords (up to 20)")
    p_ideas.add_argument("--seed", default=None, help="Comma-separated seed keywords")
    p_ideas.add_argument("--url", default=None, help="Page URL seed (urlSeed / keywordAndUrlSeed)")
    p_ideas.add_argument("--site", default=None, help="Domain seed (siteSeed, e.g. example.com)")
    p_ideas.add_argument("--limit", type=int, default=200, help="Max ideas to return (default 200)")
    p_ideas.add_argument("--max-comp", type=int, default=40, help="Max competitionIndex for low-comp section (default 40)")
    p_ideas.add_argument("--out-dir", default="docs/keywords", help="Output directory for JSON/CSV (default docs/keywords)")
    p_ideas.add_argument("--prefix", default=None, help="Output filename prefix")
    p_ideas.add_argument("--no-save", action="store_true", help="Do not write JSON/CSV files to --out-dir")
    p_ideas.add_argument("--emit-gate-draft", default=None, help="Write starter seo-gate-keywords.json draft")
    p_ideas.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _add_common_api_args(p_ideas)
    p_ideas.set_defaults(func=cmd_ideas)

    # metrics
    p_met = sub.add_parser("metrics", help="Batch-fetch historical metrics via generateKeywordHistoricalMetrics")
    p_met.add_argument("positional_keywords", nargs="*", help="Keywords to query")
    p_met.add_argument("--keywords", default=None, help="Comma-separated keywords")
    p_met.add_argument("--file", default=None, help="Text (one per line) or CSV file of keywords")
    p_met.add_argument("--sort", choices=("input", "volume", "cpc", "trend", "competition"), default="volume")
    p_met.add_argument("--out-json", default=None)
    p_met.add_argument("--out-csv", default=None)
    p_met.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _add_common_api_args(p_met)
    p_met.set_defaults(func=cmd_metrics)

    # enrich-gsc
    p_gsc = sub.add_parser("enrich-gsc", help="Enrich GSC Striking Distance queries with Ads volume & CPC")
    p_gsc.add_argument("--gsc", default=None, help="Path to gsc.json (or queries_*.json)")
    p_gsc.add_argument("--repo", default=None, help="Site repo root; auto-reads latest reports/archive/*/gsc.json")
    p_gsc.add_argument("--min-pos", type=float, default=4.0, help="Min GSC average position (default 4.0)")
    p_gsc.add_argument("--max-pos", type=float, default=20.0, help="Max GSC average position (default 20.0)")
    p_gsc.add_argument("--min-impressions", type=int, default=20, help="Min GSC impressions (default 20)")
    p_gsc.add_argument("--top", type=int, default=50, help="Max GSC queries to enrich (default 50)")
    p_gsc.add_argument("--expand-top", type=int, default=0, help="Expand top N queries via generateKeywordIdeas to find missing content gaps (default 0)")
    p_gsc.add_argument("--auto-lang", action="store_true", help="Auto-detect page locale from URL prefix (e.g. /es, /fr, /ar, /tw) and query each group in its own language (defaults --geo to ALL unless explicitly set)")
    p_gsc.add_argument("--out-json", default=None)
    p_gsc.add_argument("--out-md", default=None)
    p_gsc.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _add_common_api_args(p_gsc)
    p_gsc.set_defaults(func=cmd_enrich_gsc)

    # cache-stats
    p_cache = sub.add_parser("cache-stats", help="Inspect or prune the local SQLite keyword cache")
    p_cache.add_argument("--cache-file", default=None)
    p_cache.add_argument("--cache-ttl-days", type=int, default=DEFAULT_CACHE_TTL_DAYS)
    p_cache.add_argument("--prune", action="store_true", help="Delete expired entries")
    p_cache.set_defaults(func=cmd_cache_stats)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except AdsKeywordError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
