#!/usr/bin/env python3
"""
ga4_admin_provision.py — Idempotent GA4 Admin API (REST v1beta) Provisioner & Auditor.

Responsibility:
  Configuration-as-code lifecycle CLI for multi-site GA4 administration using plain
  HTTPS/REST (google-auth + requests, zero gRPC dependency). Reuses the existing
  dual-file local registry (`~/.config/claude-seo/google-api.json` +
  `~/.config/site-ops/sites.json`) and generic archetype templates
  (`seo-infra/config/ga4-templates.json`).

Subcommands:
  audit              Read-only health check across one site or all active sites
                     (retention, web stream, MP secret count, keyEvents, customDimensions).
  init               Idempotent 6-step provisioning for a new site:
                     check existing property -> create property -> create web stream ->
                     set 14-month retention -> sync keyEvents & customDimensions ->
                     write back local registry files + print manual link URLs.
  sync               Idempotent additive sync of retention, keyEvents, and customDimensions
                     for one site (`--site`) or all active sites (`--all`).
  create-mp-secret   Create a GA4 Measurement Protocol API secret on a web data stream
                     and optionally push it directly to Cloudflare Pages/Workers via
                     proxy-free `wrangler` (NEVER written to any JSON file).

Safety guardrails:
  - Dry-run by default: write commands (`init`, `sync`, `create-mp-secret`) only show
    planned changes until `--apply` is explicitly passed.
  - Strictly additive: never deletes properties, streams, keyEvents, or customDimensions.
  - Zero secret persistence: MP secret values are never stored in `sites.json`,
    `google-api.json`, or audit output.
  - Built-in rate limiting (`--sleep-ms`) and exponential backoff on 429/5xx.

Credential precedence:
  1. GA4_ADMIN_SERVICE_ACCOUNT_JSON env var (optional dedicated write SA JSON string)
  2. --sa-file CLI argument
  3. GA4_ADMIN_SA_FILE env var (optional dedicated write SA path)
  4. ~/.config/site-ops/ga4-admin-sa.json (if present, dedicated local write SA)
  5. Fallback to ga4_ops_query.load_credential_info() (e.g. ~/.config/claude-seo/google-api.json)

Exit codes:
  0 = ok
  1 = API/runtime error (or gaps found with `audit --strict`)
  2 = invalid arguments / missing config or credentials
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ga4_ops_query import (  # noqa: E402
    DEFAULT_CLAUDE_SEO_CONFIG,
    DEFAULT_SITES_CONFIG,
    ConfigError,
    GA4ApiError,
    _is_usable_credential_json,
    load_credential_info,
    load_sites_config,
    normalize_domain,
    resolve_property_id,
)

GA4_ADMIN_V1BETA = "https://analyticsadmin.googleapis.com/v1beta"
GA4_ADMIN_V1ALPHA = "https://analyticsadmin.googleapis.com/v1alpha"
GA4_EDIT_SCOPES = ["https://www.googleapis.com/auth/analytics.edit"]
GA4_READONLY_SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

DEFAULT_TEMPLATES_PATH = REPO_ROOT / "config" / "ga4-templates.json"
DEFAULT_ADMIN_SA_PATH = Path.home() / ".config" / "site-ops" / "ga4-admin-sa.json"

VALID_RETENTIONS = ("TWO_MONTHS", "FOURTEEN_MONTHS")
VALID_SCOPES = ("EVENT", "USER", "ITEM")
VALID_COUNTING_METHODS = ("ONCE_PER_EVENT", "ONCE_PER_SESSION")
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
EVENT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
PARAM_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")

PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


# ──────────────────────────────────────────────
# Templates & Desired Spec Resolution
# ──────────────────────────────────────────────

def load_templates(path: Path | None = None) -> dict[str, Any]:
    tpl_path = path or DEFAULT_TEMPLATES_PATH
    if not tpl_path.exists():
        raise ConfigError(f"GA4 模板文件不存在: {tpl_path}")
    try:
        data = json.loads(tpl_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"GA4 模板 JSON 解析失败 ({tpl_path}): {exc}") from exc
    if not isinstance(data, dict) or "archetypes" not in data:
        raise ConfigError(f"GA4 模板格式非法，缺少 archetypes 字段: {tpl_path}")
    return data


def _split_csv_args(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            s = part.strip()
            if s:
                out.append(s)
    return out


def parse_dimension_spec(raw: Any) -> dict[str, str]:
    """Parse a custom dimension from string ('param' / 'param:desc' / 'param:display:desc') or dict."""
    if isinstance(raw, dict):
        param = str(raw.get("parameterName") or raw.get("parameter_name") or raw.get("name") or "").strip()
        display = str(raw.get("displayName") or raw.get("display_name") or param).strip()
        desc = str(raw.get("description") or "").strip()
        scope = str(raw.get("scope") or "EVENT").strip().upper()
    elif isinstance(raw, str):
        parts = [p.strip() for p in raw.split(":")]
        param = parts[0] if parts else ""
        if len(parts) == 1:
            display, desc = param, ""
        elif len(parts) == 2:
            display, desc = param, parts[1]
        else:
            display, desc = parts[1] or param, ":".join(parts[2:]).strip()
        scope = "EVENT"
    else:
        raise ConfigError(f"自定义维度定义非法: {raw!r}")

    if not PARAM_NAME_RE.match(param):
        raise ConfigError(f"自定义维度 parameterName 非法（须以字母开头、仅含字母数字下划线、<=40字符）: {param!r}")
    if scope not in VALID_SCOPES:
        raise ConfigError(f"自定义维度 scope 非法: {scope!r}（允许: {', '.join(VALID_SCOPES)}）")
    return {
        "parameterName": param,
        "displayName": display[:82] or param,
        "description": desc[:150],
        "scope": scope,
    }


def validate_event_name(name: str) -> str:
    ev = name.strip()
    if not EVENT_NAME_RE.match(ev):
        raise ConfigError(f"事件名非法（须以字母开头、仅含字母数字下划线、<=40字符）: {name!r}")
    return ev


def resolve_desired_spec(
    *,
    site_meta: dict[str, Any] | None,
    templates: dict[str, Any],
    archetype_override: str | None = None,
    extra_packs: list[str] | None = None,
    extra_key_events: list[str] | None = None,
    extra_dimensions: list[Any] | None = None,
    retention_override: str | None = None,
    for_init: bool = False,
) -> dict[str, Any]:
    """
    Resolve desired GA4 configuration for a site by combining:
      template defaults -> archetype -> packs -> site overrides -> CLI overrides.

    To avoid creating placeholder keyEvents (like 'tool_complete') on existing sites
    that already define custom event names in `sites.json`, existing sites without
    explicit `ga4_key_events` derive their base keyEvents from `goal_event` (when set),
    while brand-new `init` sites fall back to `archetype.default_key_events`.
    """
    meta = dict(site_meta or {})
    defaults = templates.get("defaults") or {}
    packs_map = templates.get("packs") or {}
    archetypes_map = templates.get("archetypes") or {}

    archetype_name = (archetype_override or str(meta.get("archetype") or "")).strip()
    arch_cfg: dict[str, Any] = {}
    if archetype_name:
        if archetype_name not in archetypes_map:
            known = ", ".join(sorted(archetypes_map.keys()))
            raise ConfigError(f"未知站型 archetype: {archetype_name!r}（可选: {known}）")
        arch_cfg = archetypes_map[archetype_name]

    retention = (
        retention_override
        or str(meta.get("ga4_retention") or "").strip()
        or str(defaults.get("event_data_retention") or "FOURTEEN_MONTHS")
    ).upper()
    if retention not in VALID_RETENTIONS:
        raise ConfigError(f"不支持的 retention 值: {retention!r}（允许: {', '.join(VALID_RETENTIONS)}）")

    reset_on_activity = bool(
        meta.get("ga4_reset_on_activity", defaults.get("reset_user_data_on_new_activity", True))
    )

    # Resolve packs: site explicit ga4_packs overrides archetype recommended_packs; CLI packs always added
    pack_names: list[str] = []
    if "ga4_packs" in meta and isinstance(meta["ga4_packs"], list):
        pack_names.extend(str(p).strip() for p in meta["ga4_packs"] if str(p).strip())
    else:
        pack_names.extend(str(p).strip() for p in (arch_cfg.get("recommended_packs") or []) if str(p).strip())
    for p in extra_packs or []:
        if p not in pack_names:
            pack_names.append(p)

    for p in pack_names:
        if p not in packs_map:
            known = ", ".join(sorted(packs_map.keys()))
            raise ConfigError(f"未知配置包 pack: {p!r}（可选: {known}）")

    # Resolve key events (order-preserving dedup)
    key_events: list[str] = []
    seen_ke: set[str] = set()

    def _add_ke(ev_raw: str) -> None:
        ev = validate_event_name(ev_raw)
        if ev == "page_view":
            return  # page_view is never a conversion key event
        if ev not in seen_ke:
            seen_ke.add(ev)
            key_events.append(ev)

    if isinstance(meta.get("ga4_key_events"), list):
        for ev in meta["ga4_key_events"]:
            if str(ev).strip():
                _add_ke(str(ev))
    elif for_init and not meta.get("goal_event"):
        for ev in arch_cfg.get("default_key_events") or []:
            _add_ke(str(ev))
    else:
        goal_ev = str(meta.get("goal_event") or "").strip()
        if goal_ev:
            _add_ke(goal_ev)
        elif arch_cfg:
            for ev in arch_cfg.get("default_key_events") or []:
                _add_ke(str(ev))

    needs_mp_secret = bool(arch_cfg.get("needs_mp_secret", False))
    for p in pack_names:
        pcfg = packs_map[p]
        for ev in pcfg.get("key_events") or []:
            _add_ke(str(ev))
        if pcfg.get("needs_mp_secret"):
            needs_mp_secret = True

    for ev in extra_key_events or []:
        _add_ke(ev)

    # Resolve custom dimensions (dedup by parameterName, later entries override)
    dims_by_param: dict[str, dict[str, str]] = {}
    dim_order: list[str] = []

    def _add_dim(raw_dim: Any) -> None:
        parsed = parse_dimension_spec(raw_dim)
        p = parsed["parameterName"]
        if p not in dims_by_param:
            dim_order.append(p)
        dims_by_param[p] = parsed

    for d in arch_cfg.get("default_custom_dimensions") or []:
        _add_dim(d)
    for p in pack_names:
        for d in packs_map[p].get("custom_dimensions") or []:
            _add_dim(d)
    for d in meta.get("ga4_custom_dimensions") or []:
        _add_dim(d)
    for d in extra_dimensions or []:
        _add_dim(d)

    custom_dimensions = [dims_by_param[p] for p in dim_order]

    return {
        "archetype": archetype_name,
        "industry_category": str(arch_cfg.get("industry_category") or "TECHNOLOGY"),
        "time_zone": str(meta.get("time_zone") or defaults.get("time_zone") or "Asia/Shanghai"),
        "currency_code": str(meta.get("currency_code") or defaults.get("currency_code") or "USD"),
        "event_data_retention": retention,
        "reset_user_data_on_new_activity": reset_on_activity,
        "key_event_counting_method": str(defaults.get("key_event_counting_method") or "ONCE_PER_EVENT"),
        "packs": pack_names,
        "key_events": key_events,
        "custom_dimensions": custom_dimensions,
        "needs_mp_secret": needs_mp_secret,
        "max_key_events": int(defaults.get("max_key_events", 30)),
        "max_event_custom_dimensions": int(defaults.get("max_event_custom_dimensions", 50)),
    }


# ──────────────────────────────────────────────
# Credentials & Admin REST Client
# ──────────────────────────────────────────────

def load_admin_credential_info(
    sa_file: str | None = None,
    sites_config: dict[str, Any] | None = None,
    default_admin_sa: Path = DEFAULT_ADMIN_SA_PATH,
) -> tuple[dict[str, Any], str]:
    """Load credentials prioritizing dedicated GA4 Admin SA, then falling back to seo-infra chain."""
    raw_env = os.environ.get("GA4_ADMIN_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_env:
        try:
            data = json.loads(raw_env)
            if _is_usable_credential_json(data):
                return data, "env:GA4_ADMIN_SERVICE_ACCOUNT_JSON"
            raise ConfigError("GA4_ADMIN_SERVICE_ACCOUNT_JSON 不是有效的 service_account/authorized_user JSON")
        except json.JSONDecodeError as exc:
            raise ConfigError(f"GA4_ADMIN_SERVICE_ACCOUNT_JSON JSON 解析失败: {exc}") from exc

    priority_paths: list[tuple[Path, str]] = []
    if sa_file:
        priority_paths.append((Path(sa_file).expanduser(), f"--sa-file:{sa_file}"))
    env_admin_path = os.environ.get("GA4_ADMIN_SA_FILE", "").strip()
    if env_admin_path:
        priority_paths.append((Path(env_admin_path).expanduser(), "env:GA4_ADMIN_SA_FILE"))
    if default_admin_sa.exists() and default_admin_sa.is_file():
        priority_paths.append((default_admin_sa, str(default_admin_sa)))

    for p, label in priority_paths:
        if not p.exists():
            if label.startswith("--sa-file:"):
                raise ConfigError(f"指定的凭据文件不存在: {p}")
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"凭据文件 {label} JSON 解析失败: {exc}") from exc
        if _is_usable_credential_json(data):
            return data, label
        raise ConfigError(f"凭据文件 {label} 不是有效的 Google Service Account / OAuth JSON")

    return load_credential_info(sa_file=None, sites_config=sites_config)


def build_admin_access_token(
    cred_info: dict[str, Any],
    *,
    write_scope: bool = True,
    no_proxy: bool = False,
) -> str:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import credentials as oauth_creds
        from google.oauth2 import service_account
        import requests
    except ImportError as exc:
        raise ConfigError(f"缺少 Python 依赖 ({exc})。请安装: pip install google-auth requests") from exc

    scopes = GA4_EDIT_SCOPES if write_scope else GA4_READONLY_SCOPES
    cred_type = cred_info.get("type", "service_account")
    if cred_type == "authorized_user":
        creds = oauth_creds.Credentials.from_authorized_user_info(cred_info, scopes=scopes)
    else:
        creds = service_account.Credentials.from_service_account_info(cred_info, scopes=scopes)

    session = requests.Session()
    if no_proxy:
        session.trust_env = False
    creds.refresh(Request(session=session))
    if not creds.token:
        raise ConfigError("无法获取 Google OAuth2 access token，请检查凭据有效性。")
    return str(creds.token)


class GA4AdminClient:
    """Thin REST client for Google Analytics Admin API v1beta (with v1alpha fallback for MP secrets)."""

    def __init__(
        self,
        access_token: str,
        *,
        no_proxy: bool = False,
        timeout: int = 30,
        sleep_ms: int = 350,
        max_retries: int = 4,
        session: Any = None,
    ):
        import requests

        self._token = access_token
        self._timeout = timeout
        self._sleep_s = max(0.0, sleep_ms / 1000.0)
        self._max_retries = max(0, max_retries)
        self._session = session or requests.Session()
        if no_proxy and hasattr(self._session, "trust_env"):
            self._session.trust_env = False
        self._last_write_ts = 0.0

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _throttle_write(self) -> None:
        if self._sleep_s <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._last_write_ts
        if self._last_write_ts > 0 and elapsed < self._sleep_s:
            time.sleep(self._sleep_s - elapsed)
        self._last_write_ts = time.monotonic()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        api_base: str = GA4_ADMIN_V1BETA,
    ) -> dict[str, Any]:
        is_write = method.upper() in ("POST", "PATCH", "PUT", "DELETE")
        if is_write:
            self._throttle_write()

        url = f"{api_base}/{path.lstrip('/')}"
        if params:
            query = urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"

        attempt = 0
        while True:
            resp = self._session.request(
                method=method.upper(),
                url=url,
                headers=self._headers(),
                json=body,
                timeout=self._timeout,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self._max_retries:
                backoff = min(8.0, (2 ** attempt) * 0.6)
                time.sleep(backoff)
                attempt += 1
                continue

            if resp.status_code >= 400:
                msg = resp.text[:500]
                raw: Any = None
                try:
                    raw = resp.json()
                    err = raw.get("error", {}) if isinstance(raw, dict) else {}
                    if isinstance(err, dict) and err.get("message"):
                        msg = f"{err.get('status', resp.status_code)}: {err['message']}"
                except Exception:
                    pass
                raise GA4ApiError(resp.status_code, msg, raw)

            if not resp.text or not resp.text.strip():
                return {}
            return resp.json()

    def _paginate(
        self,
        path: str,
        collection_key: str,
        *,
        params: dict[str, Any] | None = None,
        api_base: str = GA4_ADMIN_V1BETA,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        base_params = dict(params or {})
        base_params.setdefault("pageSize", 200)
        while True:
            req_params = dict(base_params)
            if page_token:
                req_params["pageToken"] = page_token
            data = self.request("GET", path, params=req_params, api_base=api_base)
            chunk = data.get(collection_key) or []
            if isinstance(chunk, list):
                items.extend(chunk)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return items

    # ── Read methods ──

    def list_account_summaries(self) -> list[dict[str, Any]]:
        return self._paginate("accountSummaries", "accountSummaries")

    def get_property(self, property_id: str) -> dict[str, Any]:
        return self.request("GET", f"properties/{property_id}")

    def get_data_retention(self, property_id: str) -> dict[str, Any]:
        return self.request("GET", f"properties/{property_id}/dataRetentionSettings")

    def list_data_streams(self, property_id: str) -> list[dict[str, Any]]:
        return self._paginate(f"properties/{property_id}/dataStreams", "dataStreams")

    def list_key_events(self, property_id: str) -> list[dict[str, Any]]:
        return self._paginate(f"properties/{property_id}/keyEvents", "keyEvents")

    def list_custom_dimensions(self, property_id: str) -> list[dict[str, Any]]:
        return self._paginate(f"properties/{property_id}/customDimensions", "customDimensions")

    def list_mp_secrets_metadata(self, stream_name: str) -> tuple[list[dict[str, str]], str]:
        """List MP secrets returning ONLY non-secret metadata (name, displayName); never exposes secretValue."""
        api_used = "v1beta"
        try:
            raw_list = self._paginate(
                f"{stream_name}/measurementProtocolSecrets",
                "measurementProtocolSecrets",
                api_base=GA4_ADMIN_V1BETA,
            )
        except GA4ApiError as exc:
            if exc.status_code in (400, 404):
                api_used = "v1alpha"
                raw_list = self._paginate(
                    f"{stream_name}/measurementProtocolSecrets",
                    "measurementProtocolSecrets",
                    api_base=GA4_ADMIN_V1ALPHA,
                )
            else:
                raise
        safe = [
            {
                "name": str(item.get("name") or ""),
                "displayName": str(item.get("displayName") or ""),
            }
            for item in raw_list
        ]
        return safe, api_used

    # ── Write methods ──

    def create_property(
        self,
        *,
        account_resource: str,
        display_name: str,
        time_zone: str,
        currency_code: str,
        industry_category: str,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "properties",
            body={
                "parent": account_resource,
                "displayName": display_name,
                "timeZone": time_zone,
                "currencyCode": currency_code,
                "industryCategory": industry_category,
            },
        )

    def create_web_data_stream(self, property_id: str, *, display_name: str, default_uri: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"properties/{property_id}/dataStreams",
            body={
                "type": "WEB_DATA_STREAM",
                "displayName": display_name,
                "webStreamData": {"defaultUri": default_uri},
            },
        )

    def update_data_retention(
        self,
        property_id: str,
        *,
        event_data_retention: str,
        reset_user_data_on_new_activity: bool = True,
        user_data_retention: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "eventDataRetention": event_data_retention,
            "resetUserDataOnNewActivity": reset_user_data_on_new_activity,
        }
        mask_fields = ["eventDataRetention", "resetUserDataOnNewActivity"]
        if user_data_retention:
            body["userDataRetention"] = user_data_retention
            mask_fields.append("userDataRetention")
        return self.request(
            "PATCH",
            f"properties/{property_id}/dataRetentionSettings",
            params={"updateMask": ",".join(mask_fields)},
            body=body,
        )

    def create_key_event(
        self,
        property_id: str,
        *,
        event_name: str,
        counting_method: str = "ONCE_PER_EVENT",
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"properties/{property_id}/keyEvents",
            body={
                "eventName": event_name,
                "countingMethod": counting_method,
            },
        )

    def create_custom_dimension(self, property_id: str, dim: dict[str, str]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "parameterName": dim["parameterName"],
            "displayName": dim.get("displayName") or dim["parameterName"],
            "scope": dim.get("scope") or "EVENT",
        }
        if dim.get("description"):
            payload["description"] = dim["description"]
        return self.request(
            "POST",
            f"properties/{property_id}/customDimensions",
            body=payload,
        )

    def create_mp_secret(self, stream_name: str, *, display_name: str) -> tuple[dict[str, Any], str]:
        try:
            res = self.request(
                "POST",
                f"{stream_name}/measurementProtocolSecrets",
                body={"displayName": display_name},
                api_base=GA4_ADMIN_V1BETA,
            )
            return res, "v1beta"
        except GA4ApiError as exc:
            if exc.status_code in (400, 404):
                res = self.request(
                    "POST",
                    f"{stream_name}/measurementProtocolSecrets",
                    body={"displayName": display_name},
                    api_base=GA4_ADMIN_V1ALPHA,
                )
                return res, "v1alpha"
            raise


# ──────────────────────────────────────────────
# Registry Atomic Write-Back (Zero Secrets!)
# ──────────────────────────────────────────────

def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_claude_seo_registry(
    path: Path,
    *,
    domain: str,
    property_id: str,
    gsc: str | None = None,
) -> bool:
    """Idempotently upsert domain -> {gsc, ga4} in ~/.config/claude-seo/google-api.json."""
    norm = normalize_domain(domain)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path} 顶层必须是 JSON 对象")
    else:
        data = {}

    props = data.setdefault("properties", {})
    if not isinstance(props, dict):
        raise ConfigError(f"{path} 的 properties 字段必须是对象")

    existing = dict(props.get(norm) or {}) if isinstance(props.get(norm), dict) else {}
    target_ga4 = f"properties/{property_id}"
    target_gsc = existing.get("gsc") or gsc or f"sc-domain:{norm}"
    new_entry = dict(existing)
    new_entry["gsc"] = target_gsc
    new_entry["ga4"] = target_ga4

    if props.get(norm) == new_entry:
        return False
    props[norm] = new_entry
    _atomic_write_json(path, data)
    return True


def update_sites_registry(
    path: Path,
    *,
    domain: str,
    archetype: str | None = None,
    stack: str | None = None,
    repo: str | None = None,
    measurement_id: str | None = None,
    stream_id: str | None = None,
    goal_event: str | None = None,
    key_events: list[str] | None = None,
    packs: list[str] | None = None,
    create_if_missing: bool = False,
) -> bool:
    """
    Idempotently update non-secret metadata in ~/.config/site-ops/sites.json.
    Never overwrites existing user fields (`repo`, `funnel_steps`, `clarity_script`, etc.)
    and never stores secrets.
    """
    norm = normalize_domain(domain)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path} 顶层必须是 JSON 对象")
    else:
        if not create_if_missing:
            return False
        data = {"sites": {}}

    sites = data.setdefault("sites", {})
    if not isinstance(sites, dict):
        raise ConfigError(f"{path} 的 sites 字段必须是对象")

    if norm not in sites and not create_if_missing:
        return False

    existing = dict(sites.get(norm) or {}) if isinstance(sites.get(norm), dict) else {}
    updated = dict(existing)

    if repo and not updated.get("repo"):
        updated["repo"] = str(Path(repo).expanduser())
    if stack and not updated.get("stack"):
        updated["stack"] = stack
    if archetype and not updated.get("archetype"):
        updated["archetype"] = archetype
    if create_if_missing and "log_file" not in updated:
        updated["log_file"] = "reports/ops-log.md"
    if goal_event and not updated.get("goal_event"):
        updated["goal_event"] = goal_event
    if measurement_id:
        updated["ga4_measurement_id"] = measurement_id
    if stream_id:
        updated["ga4_stream_id"] = stream_id
    if key_events is not None and not updated.get("ga4_key_events") and create_if_missing:
        updated["ga4_key_events"] = list(key_events)
    if packs is not None and packs and not updated.get("ga4_packs") and create_if_missing:
        updated["ga4_packs"] = list(packs)

    if sites.get(norm) == updated:
        return False
    sites[norm] = updated
    _atomic_write_json(path, data)
    return True


# ──────────────────────────────────────────────
# Core Operations: Audit / Sync / Init / MP Secret
# ──────────────────────────────────────────────

def _extract_numeric_id(resource_name: str) -> str:
    if not resource_name:
        return ""
    return resource_name.rstrip("/").split("/")[-1]


def _pick_web_stream(streams: list[dict[str, Any]], domain: str | None = None) -> dict[str, Any] | None:
    web_streams = [s for s in streams if s.get("type") == "WEB_DATA_STREAM"]
    if not web_streams:
        return None
    if domain:
        norm = normalize_domain(domain)
        for s in web_streams:
            uri = str((s.get("webStreamData") or {}).get("defaultUri") or "")
            if normalize_domain(uri) == norm:
                return s
    return web_streams[0]


def inspect_property_state(
    client: GA4AdminClient,
    property_id: str,
    domain: str | None = None,
) -> dict[str, Any]:
    """Fetch complete live state of a GA4 property (read-only, zero secrets exposed)."""
    prop = client.get_property(property_id)
    retention = client.get_data_retention(property_id)
    streams = client.list_data_streams(property_id)
    key_events = client.list_key_events(property_id)
    custom_dims = client.list_custom_dimensions(property_id)

    web_stream = _pick_web_stream(streams, domain=domain)
    mp_secrets: list[dict[str, str]] = []
    mp_api = ""
    mp_error: str | None = None
    if web_stream and web_stream.get("name"):
        try:
            mp_secrets, mp_api = client.list_mp_secrets_metadata(web_stream["name"])
        except GA4ApiError as exc:
            mp_error = f"HTTP {exc.status_code}: {exc}"

    return {
        "property_id": property_id,
        "account": str(prop.get("account") or prop.get("parent") or ""),
        "display_name": str(prop.get("displayName") or ""),
        "time_zone": str(prop.get("timeZone") or ""),
        "currency_code": str(prop.get("currencyCode") or ""),
        "industry_category": str(prop.get("industryCategory") or ""),
        "event_data_retention": str(retention.get("eventDataRetention") or ""),
        "user_data_retention": str(retention.get("userDataRetention") or ""),
        "reset_user_data_on_new_activity": bool(retention.get("resetUserDataOnNewActivity", False)),
        "web_stream": {
            "name": str(web_stream.get("name") or ""),
            "stream_id": _extract_numeric_id(str(web_stream.get("name") or "")),
            "measurement_id": str((web_stream.get("webStreamData") or {}).get("measurementId") or ""),
            "default_uri": str((web_stream.get("webStreamData") or {}).get("defaultUri") or ""),
        } if web_stream else None,
        "mp_secrets": mp_secrets,
        "mp_secret_count": len(mp_secrets),
        "mp_api": mp_api,
        "mp_error": mp_error,
        "key_events": [str(k.get("eventName") or "") for k in key_events if k.get("eventName")],
        "custom_dimensions": [
            {
                "name": str(d.get("name") or ""),
                "parameterName": str(d.get("parameterName") or ""),
                "displayName": str(d.get("displayName") or ""),
                "scope": str(d.get("scope") or "EVENT"),
            }
            for d in custom_dims
            if d.get("parameterName")
        ],
    }


def compute_sync_diff(state: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
    """Compare live property state against desired spec and return additive changes + warnings."""
    retention_change: dict[str, Any] | None = None
    cur_ret = state.get("event_data_retention")
    cur_reset = bool(state.get("reset_user_data_on_new_activity", False))
    cur_user_ret = state.get("user_data_retention")
    want_ret = desired["event_data_retention"]
    want_reset = bool(desired["reset_user_data_on_new_activity"])
    need_user_ret = (
        want_ret == "FOURTEEN_MONTHS"
        and bool(cur_user_ret)
        and cur_user_ret != "FOURTEEN_MONTHS"
    )
    if cur_ret != want_ret or cur_reset != want_reset or need_user_ret:
        retention_change = {
            "from": {"eventDataRetention": cur_ret, "resetUserDataOnNewActivity": cur_reset},
            "to": {
                "eventDataRetention": want_ret,
                "resetUserDataOnNewActivity": want_reset,
                **({"userDataRetention": "FOURTEEN_MONTHS"} if need_user_ret else {}),
            },
        }

    existing_ke = set(state.get("key_events") or [])
    missing_ke = [ev for ev in desired["key_events"] if ev not in existing_ke]

    existing_dims = {d["parameterName"] for d in (state.get("custom_dimensions") or [])}
    missing_dims = [d for d in desired["custom_dimensions"] if d["parameterName"] not in existing_dims]

    warnings: list[str] = []
    if not state.get("web_stream"):
        warnings.append("缺少 WEB_DATA_STREAM 数据流")
    if desired.get("needs_mp_secret") and state.get("mp_secret_count", 0) == 0 and not state.get("mp_error"):
        warnings.append("付费/混合站尚未创建 Measurement Protocol API Secret（可用 create-mp-secret 创建）")
    if state.get("mp_error"):
        warnings.append(f"无法读取 MP 密钥列表（{state['mp_error']}）")

    ke_after = len(existing_ke) + len(missing_ke)
    max_ke = desired.get("max_key_events", 30)
    if ke_after > max_ke:
        warnings.append(f"关键事件总数将达到 {ke_after}，超过免费版上限 {max_ke}")

    event_dims_existing = sum(
        1 for d in (state.get("custom_dimensions") or []) if d.get("scope", "EVENT") == "EVENT"
    )
    event_dims_adding = sum(1 for d in missing_dims if d.get("scope", "EVENT") == "EVENT")
    max_dims = desired.get("max_event_custom_dimensions", 50)
    if event_dims_existing + event_dims_adding > max_dims:
        warnings.append(f"事件级自定义维度总数将达到 {event_dims_existing + event_dims_adding}，超过免费版上限 {max_dims}")

    has_changes = bool(retention_change or missing_ke or missing_dims)
    return {
        "retention_change": retention_change,
        "missing_key_events": missing_ke,
        "missing_custom_dimensions": missing_dims,
        "warnings": warnings,
        "has_changes": has_changes,
    }


def apply_sync_diff(
    client: GA4AdminClient,
    property_id: str,
    diff: dict[str, Any],
    desired: dict[str, Any],
    *,
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Execute (or dry-run describe) additive sync operations on a GA4 property."""
    actions: list[dict[str, Any]] = []

    if diff["retention_change"]:
        target = diff["retention_change"]["to"]
        act: dict[str, Any] = {
            "type": "update_data_retention",
            "property_id": property_id,
            "from": diff["retention_change"]["from"]["eventDataRetention"],
            "to": target["eventDataRetention"],
            "status": "planned",
        }
        if apply:
            client.update_data_retention(
                property_id,
                event_data_retention=target["eventDataRetention"],
                reset_user_data_on_new_activity=bool(target["resetUserDataOnNewActivity"]),
                user_data_retention=target.get("userDataRetention"),
            )
            act["status"] = "applied"
        actions.append(act)

    for ev in diff["missing_key_events"]:
        act = {
            "type": "create_key_event",
            "property_id": property_id,
            "eventName": ev,
            "countingMethod": desired.get("key_event_counting_method", "ONCE_PER_EVENT"),
            "status": "planned",
        }
        if apply:
            client.create_key_event(
                property_id,
                event_name=ev,
                counting_method=act["countingMethod"],
            )
            act["status"] = "applied"
        actions.append(act)

    for dim in diff["missing_custom_dimensions"]:
        act = {
            "type": "create_custom_dimension",
            "property_id": property_id,
            "parameterName": dim["parameterName"],
            "displayName": dim["displayName"],
            "scope": dim["scope"],
            "status": "planned",
        }
        if apply:
            client.create_custom_dimension(property_id, dim)
            act["status"] = "applied"
        actions.append(act)

    return actions


def build_manual_link_urls(account_resource: str, property_id: str) -> dict[str, str]:
    acc_id = _extract_numeric_id(account_resource)
    prefix = f"a{acc_id}p{property_id}" if acc_id else f"p{property_id}"
    return {
        "search_console": f"https://analytics.google.com/analytics/web/#/{prefix}/admin/productlinks/search-console",
        "adsense": f"https://analytics.google.com/analytics/web/#/{prefix}/admin/productlinks/adsense",
        "admin_home": f"https://analytics.google.com/analytics/web/#/{prefix}/admin",
    }


def resolve_account_resource(client: GA4AdminClient, account_arg: str | None) -> tuple[str, list[dict[str, Any]]]:
    summaries = client.list_account_summaries()
    if account_arg:
        raw = account_arg.strip()
        target = raw if raw.startswith("accounts/") else f"accounts/{raw}"
        if not re.match(r"^accounts/\d+$", target):
            raise ConfigError(f"GA4 账号 ID 格式非法（示例: accounts/123456789 或 123456789）: {account_arg}")
        return target, summaries

    if len(summaries) == 1:
        acc = str(summaries[0].get("account") or "")
        if acc:
            return acc, summaries
    if not summaries:
        raise ConfigError("当前凭据下未找到任何 GA4 账号（accountSummaries 为空），请检查权限。")
    choices = ", ".join(f"{s.get('account')} ({s.get('displayName')})" for s in summaries)
    raise ConfigError(f"检测到多个 GA4 账号，请显式传入 --account: {choices}")


def find_existing_property_for_domain(
    client: GA4AdminClient,
    domain: str,
    account_summaries: list[dict[str, Any]],
    sites_config: dict[str, Any],
) -> tuple[str | None, str]:
    """
    Idempotently detect whether a GA4 property already exists for `domain`, checking:
      1. Local registry (`sites.json` / `google-api.json`)
      2. Remote `accountSummaries` displayName exact match or webStream `defaultUri` match
    Returns (property_id_or_None, match_reason).
    """
    norm = normalize_domain(domain)
    sites_map = sites_config.get("sites") or {}
    if norm in sites_map:
        pid_raw = str(sites_map[norm].get("ga4_property_id") or sites_map[norm].get("property_id") or "").strip()
        if pid_raw.startswith("properties/"):
            pid_raw = pid_raw.split("/", 1)[1]
        if pid_raw.isdigit():
            return pid_raw, "local_registry"

    # Match remote property by displayName or web stream defaultUri
    candidate_pids: list[str] = []
    for acc in account_summaries:
        for ps in acc.get("propertySummaries") or []:
            prop_res = str(ps.get("property") or "")
            pid = _extract_numeric_id(prop_res)
            if not pid.isdigit():
                continue
            dname = normalize_domain(str(ps.get("displayName") or ""))
            if dname == norm or dname == norm.split(".")[0]:
                candidate_pids.append(pid)

    # Verify candidates via dataStreams first; fallback to displayName match
    for pid in candidate_pids:
        try:
            streams = client.list_data_streams(pid)
            for s in streams:
                uri = str((s.get("webStreamData") or {}).get("defaultUri") or "")
                if normalize_domain(uri) == norm:
                    return pid, "remote_web_stream"
        except GA4ApiError:
            continue

    for acc in account_summaries:
        for ps in acc.get("propertySummaries") or []:
            prop_res = str(ps.get("property") or "")
            pid = _extract_numeric_id(prop_res)
            if pid.isdigit() and normalize_domain(str(ps.get("displayName") or "")) == norm:
                return pid, "remote_display_name"

    return None, ""


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def push_secret_to_cloudflare(
    *,
    secret_value: str,
    secret_name: str = "GA4_API_SECRET",
    pages_project: str | None = None,
    worker_name: str | None = None,
) -> dict[str, Any]:
    """Push secret via proxy-free `npx wrangler` reading from stdin (never passes secret in argv)."""
    if bool(pages_project) == bool(worker_name):
        raise ConfigError("请二选一提供 --push-cf-pages 或 --push-cf-worker")

    if pages_project:
        cmd = ["npx", "wrangler", "pages", "secret", "put", secret_name, "--project-name", pages_project]
        target = f"cf-pages:{pages_project}"
    else:
        cmd = ["npx", "wrangler", "secret", "put", secret_name, "--name", str(worker_name)]
        target = f"cf-worker:{worker_name}"

    env = {k: v for k, v in os.environ.items() if k not in PROXY_ENV_VARS}
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"

    proc = subprocess.run(
        cmd,
        input=secret_value + "\n",
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
    )
    return {
        "target": target,
        "secret_name": secret_name,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
        "stderr": (proc.stderr or "").strip()[:300],
    }


# ──────────────────────────────────────────────
# Target Site Resolution & Formatters
# ──────────────────────────────────────────────

def collect_target_sites(
    sites_config: dict[str, Any],
    *,
    site: str | None = None,
    property_id: str | None = None,
    include_all: bool = False,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return list of (label_domain, numeric_property_id, site_meta)."""
    if property_id or site:
        pid, meta = resolve_property_id(property_id, site, sites_config)
        label = normalize_domain(site) if site else (meta.get("domain") or f"properties/{pid}")
        return [(label, pid, meta)]

    if not include_all:
        raise ConfigError("请指定 --site <域名>、--property <ID> 或 --all")

    sites_map = sites_config.get("sites") or {}
    # Load raw sites.json (if exists) to identify registered sites vs google-api-only sites
    targets: list[tuple[str, str, dict[str, Any]]] = []
    for dom in sorted(sites_map.keys()):
        meta = sites_map[dom]
        if not isinstance(meta, dict):
            continue
        status = str(meta.get("status") or "active").strip().lower()
        if status != "active":
            continue
        # Only auto-include sites that have repo/archetype (i.e. present in sites.json, not ignored-only)
        if not meta.get("archetype") and not meta.get("repo"):
            continue
        pid_raw = str(meta.get("ga4_property_id") or meta.get("property_id") or "").strip()
        if pid_raw.startswith("properties/"):
            pid_raw = pid_raw.split("/", 1)[1]
        if not pid_raw.isdigit():
            continue
        targets.append((dom, pid_raw, meta))
    return targets


def format_audit_markdown(rows: list[dict[str, Any]]) -> str:
    lines = [
        "# GA4 Admin 资产巡检报告",
        "",
        "| 站点（Property ID） | 站型 | 数据留存 | 数据流 & MP 密钥 | 关键事件 (`已配/上限`) | 自定义维度 (`已配/上限`) | 状态 & 缺口 |",
        "| :--- | :--- | :---: | :--- | :--- | :--- | :--- |",
    ]
    for r in rows:
        st = r["state"]
        df = r["diff"]
        des = r["desired"]
        ret = st["event_data_retention"] or "?"
        ret_icon = "🟢" if ret == des["event_data_retention"] else "🔴"
        ws = st.get("web_stream")
        if ws:
            mp_str = f"{st['mp_secret_count']} 密钥" if not st.get("mp_error") else "无权限读密钥"
            stream_cell = f"`{ws['measurement_id']}` ({mp_str})"
        else:
            stream_cell = "🔴 缺 Web 流"

        ke_cell = f"{len(st['key_events'])}/{des['max_key_events']}"
        dim_cell = f"{len(st['custom_dimensions'])}/{des['max_event_custom_dimensions']}"

        gaps: list[str] = []
        if df["retention_change"]:
            gaps.append(f"留存 `{ret}`→`{des['event_data_retention']}`")
        if df["missing_key_events"]:
            gaps.append("缺关键事件: " + ", ".join(f"`{e}`" for e in df["missing_key_events"]))
        if df["missing_custom_dimensions"]:
            gaps.append("缺维度: " + ", ".join(f"`{d['parameterName']}`" for d in df["missing_custom_dimensions"]))
        for w in df["warnings"]:
            gaps.append(f"⚠️ {w}")

        status_cell = "🟢 完整" if not gaps else " · ".join(gaps)
        lines.append(
            f"| **`{r['domain']}`** (`{r['property_id']}`) | `{des['archetype'] or '—'}` | "
            f"{ret_icon} `{ret}` | {stream_cell} | {ke_cell} | {dim_cell} | {status_cell} |"
        )
    lines.append("")
    total_gaps = sum(1 for r in rows if r["diff"]["has_changes"] or r["diff"]["warnings"])
    lines.append(f"- **巡检站点数**：`{len(rows)}` · **存在缺口/提示**：`{total_gaps}`")
    return "\n".join(lines)


def format_sync_markdown(results: list[dict[str, Any]], *, apply: bool) -> str:
    mode_tag = "APPLY（已执行写入）" if apply else "DRY-RUN（仅预览，未写入，追加 --apply 执行）"
    lines = [f"# GA4 Admin 配置同步 · {mode_tag}", ""]
    for r in results:
        lines.append(f"## `{r['domain']}` (`properties/{r['property_id']}`)")
        if not r["actions"] and not r["diff"]["warnings"]:
            lines.append("- ✅ 已全部对齐，无需变更。")
        else:
            for act in r["actions"]:
                badge = "✅" if act["status"] == "applied" else "📝 [dry-run]"
                t = act["type"]
                if t == "update_data_retention":
                    lines.append(f"- {badge} 调整数据留存期：`{act['from']}` → **`{act['to']}`** (`resetUserDataOnNewActivity=true`)")
                elif t == "create_key_event":
                    lines.append(f"- {badge} 注册关键事件：`{act['eventName']}` (`{act['countingMethod']}`)")
                elif t == "create_custom_dimension":
                    lines.append(f"- {badge} 注册自定义维度：`{act['parameterName']}` (`scope={act['scope']}`)")
            for w in r["diff"]["warnings"]:
                lines.append(f"- ⚠️ {w}")
        if r.get("registry_updated"):
            lines.append(f"- 💾 已回写本地配置：{', '.join(f'`{p}`' for p in r['registry_updated'])}")
        lines.append("")
    return "\n".join(lines)


def format_init_markdown(res: dict[str, Any]) -> str:
    mode_tag = "APPLY（已执行）" if res["apply"] else "DRY-RUN（仅预览，追加 --apply 执行）"
    lines = [
        f"# GA4 新站初始化 · `{res['domain']}` · {mode_tag}",
        "",
        f"- **GA4 账号**：`{res['account']}`",
        f"- **站型模板**：`{res['desired']['archetype']}`（`industryCategory={res['desired']['industry_category']}`, `tz={res['desired']['time_zone']}`, `currency={res['desired']['currency_code']}`）",
        f"- **Property ID**：`{res['property_id'] or '<待创建>'}`" + (f"（复用已有：{res['existing_match_reason']}）" if res.get("reused_property") else ""),
        f"- **Web Stream / Measurement ID**：`{res.get('measurement_id') or '<待创建>'}`" + (f" (`stream_id={res['stream_id']}`)" if res.get("stream_id") else ""),
        "",
        "## 执行步骤",
    ]
    for step in res["steps"]:
        badge = "✅" if step["status"] in ("applied", "reused", "ok") else "📝 [dry-run]"
        lines.append(f"- {badge} **{step['step']}** — {step['detail']}")
    if res.get("warnings"):
        lines.append("")
        lines.append("## 提示")
        for w in res["warnings"]:
            lines.append(f"- ⚠️ {w}")
    if res.get("manual_links"):
        lines.append("")
        lines.append("## 人工关联直达（Admin API 暂不支持纯 Service Account 写入）")
        lines.append(f"- **Search Console 关联**：{res['manual_links']['search_console']}")
        lines.append(f"- **AdSense 关联**：{res['manual_links']['adsense']}")
    if res.get("measurement_id"):
        lines.append("")
        lines.append("## 站点环境变量参考")
        lines.append(f"```env\nPUBLIC_GA4_ID={res['measurement_id']}\nGA4_MEASUREMENT_ID={res['measurement_id']}\n```")
    return "\n".join(lines)


# ──────────────────────────────────────────────
# Subcommand Handlers
# ──────────────────────────────────────────────

def run_audit(client: GA4AdminClient, args: argparse.Namespace, sites_config: dict[str, Any], templates: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    use_all = bool(args.all or (not args.site and not args.property))
    targets = collect_target_sites(sites_config, site=args.site, property_id=args.property, include_all=use_all)
    if not targets:
        raise ConfigError("未找到可巡检的活跃站点（请检查 ~/.config/site-ops/sites.json 或传入 --site / --property）。")

    extra_packs = _split_csv_args(args.pack)
    rows: list[dict[str, Any]] = []
    for dom, pid, meta in targets:
        state = inspect_property_state(client, pid, domain=dom)
        desired = resolve_desired_spec(site_meta=meta, templates=templates, extra_packs=extra_packs)
        diff = compute_sync_diff(state, desired)
        rows.append({"domain": dom, "property_id": pid, "state": state, "desired": desired, "diff": diff})

    payload = {"command": "audit", "sites": rows}
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_audit_markdown(rows))

    has_any_gap = any(r["diff"]["has_changes"] or r["diff"]["warnings"] for r in rows)
    return (1 if args.strict and has_any_gap else 0), payload


def run_sync(
    client: GA4AdminClient,
    args: argparse.Namespace,
    sites_config: dict[str, Any],
    templates: dict[str, Any],
    *,
    sites_path: Path,
) -> tuple[int, dict[str, Any]]:
    targets = collect_target_sites(sites_config, site=args.site, property_id=args.property, include_all=bool(args.all))
    if not targets:
        raise ConfigError("未找到可同步的站点。请传入 --site <域名>、--property <ID> 或 --all。")

    extra_packs = _split_csv_args(args.pack)
    extra_ke = _split_csv_args(args.add_key_event)
    extra_dims = _split_csv_args(args.add_dim)

    results: list[dict[str, Any]] = []
    for dom, pid, meta in targets:
        state = inspect_property_state(client, pid, domain=dom)
        desired = resolve_desired_spec(
            site_meta=meta,
            templates=templates,
            archetype_override=args.archetype,
            extra_packs=extra_packs,
            extra_key_events=extra_ke,
            extra_dimensions=extra_dims,
            retention_override=args.retention,
        )
        diff = compute_sync_diff(state, desired)
        actions = apply_sync_diff(client, pid, diff, desired, apply=bool(args.apply))

        reg_updated: list[str] = []
        if args.apply and not args.no_write_registry and state.get("web_stream") and DOMAIN_RE.match(dom):
            ws = state["web_stream"]
            if update_sites_registry(
                sites_path,
                domain=dom,
                measurement_id=ws.get("measurement_id") or None,
                stream_id=ws.get("stream_id") or None,
                create_if_missing=False,
            ):
                reg_updated.append(str(sites_path))

        results.append({
            "domain": dom,
            "property_id": pid,
            "desired": desired,
            "diff": diff,
            "actions": actions,
            "registry_updated": reg_updated,
        })

    payload = {"command": "sync", "apply": bool(args.apply), "results": results}
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_sync_markdown(results, apply=bool(args.apply)))
    return 0, payload


def run_init(
    client: GA4AdminClient,
    args: argparse.Namespace,
    sites_config: dict[str, Any],
    templates: dict[str, Any],
    *,
    sites_path: Path,
    claude_seo_path: Path,
) -> tuple[int, dict[str, Any]]:
    domain = normalize_domain(args.domain)
    if not DOMAIN_RE.match(domain):
        raise ConfigError(f"域名格式不合法: {args.domain!r}")

    existing_meta = dict((sites_config.get("sites") or {}).get(domain) or {})
    if args.time_zone:
        existing_meta["time_zone"] = args.time_zone
    if args.currency:
        existing_meta["currency_code"] = args.currency

    extra_packs = _split_csv_args(args.pack)
    extra_ke = _split_csv_args(args.add_key_event)
    extra_dims = _split_csv_args(args.add_dim)

    desired = resolve_desired_spec(
        site_meta=existing_meta,
        templates=templates,
        archetype_override=args.archetype,
        extra_packs=extra_packs,
        extra_key_events=extra_ke,
        extra_dimensions=extra_dims,
        retention_override=args.retention,
        for_init=True,
    )

    account_res, summaries = resolve_account_resource(client, args.account)
    display_name = (args.display_name or domain).strip()
    default_uri = f"https://{domain}"
    steps: list[dict[str, Any]] = []
    warnings: list[str] = []

    # Step 1: Idempotent check for existing property
    existing_pid: str | None = None
    match_reason = ""
    if args.property:
        existing_pid = args.property.replace("properties/", "").strip()
        match_reason = "cli_property"
    else:
        existing_pid, match_reason = find_existing_property_for_domain(client, domain, summaries, sites_config)

    reused_property = existing_pid is not None
    property_id = existing_pid or ""

    # Step 2: Create or reuse property
    if reused_property:
        steps.append({"step": "1. 媒体资源检查", "status": "reused", "detail": f"命中已有资源 `properties/{property_id}`（来源：{match_reason}），跳过重复创建"})
    elif args.apply:
        created = client.create_property(
            account_resource=account_res,
            display_name=display_name,
            time_zone=desired["time_zone"],
            currency_code=desired["currency_code"],
            industry_category=desired["industry_category"],
        )
        property_id = _extract_numeric_id(str(created.get("name") or ""))
        steps.append({"step": "1. 创建媒体资源", "status": "applied", "detail": f"已创建 `properties/{property_id}` (`{display_name}`)"})
    else:
        steps.append({"step": "1. 创建媒体资源", "status": "planned", "detail": f"将在 `{account_res}` 下新建 Property `{display_name}` (`{desired['industry_category']}`, `{desired['time_zone']}`, `{desired['currency_code']}`)"})

    # Step 3-5: Inspect existing or plan brand-new stream/retention/events/dims
    measurement_id = ""
    stream_id = ""
    stream_name = ""

    if property_id:
        state = inspect_property_state(client, property_id, domain=domain)
        account_res = state.get("account") or account_res
        ws = state.get("web_stream")
        if ws:
            measurement_id = ws["measurement_id"]
            stream_id = ws["stream_id"]
            stream_name = ws["name"]
            steps.append({"step": "2. Web 数据流", "status": "reused", "detail": f"复用已有数据流 `{measurement_id}` (`{ws['default_uri']}`)"})
        elif args.apply:
            created_ws = client.create_web_data_stream(property_id, display_name=display_name, default_uri=default_uri)
            stream_name = str(created_ws.get("name") or "")
            stream_id = _extract_numeric_id(stream_name)
            measurement_id = str((created_ws.get("webStreamData") or {}).get("measurementId") or "")
            steps.append({"step": "2. 创建 Web 数据流", "status": "applied", "detail": f"已创建 `{measurement_id}` (`{default_uri}`)"})
            state["web_stream"] = {"name": stream_name, "stream_id": stream_id, "measurement_id": measurement_id, "default_uri": default_uri}
        else:
            steps.append({"step": "2. 创建 Web 数据流", "status": "planned", "detail": f"将为 `properties/{property_id}` 新建 Web 流 `{default_uri}`"})

        diff = compute_sync_diff(state, desired)
        warnings.extend(diff["warnings"])
        sync_actions = apply_sync_diff(client, property_id, diff, desired, apply=bool(args.apply))
        if not sync_actions:
            steps.append({"step": "3. 留存期 / 关键事件 / 维度", "status": "ok", "detail": "已与站型模板完全对齐"})
        else:
            for act in sync_actions:
                if act["type"] == "update_data_retention":
                    steps.append({"step": "3. 调整数据留存期", "status": act["status"], "detail": f"`{act['from']}` → `{act['to']}`"})
                elif act["type"] == "create_key_event":
                    steps.append({"step": "4. 注册关键事件", "status": act["status"], "detail": f"`{act['eventName']}`"})
                elif act["type"] == "create_custom_dimension":
                    steps.append({"step": "5. 注册自定义维度", "status": act["status"], "detail": f"`{act['parameterName']}` (`{act['scope']}`)"})
    else:
        # Brand-new dry-run plan
        steps.append({"step": "2. 创建 Web 数据流", "status": "planned", "detail": f"新建 Web 流 `{default_uri}` 并提取 `G-XXXX`"})
        steps.append({"step": "3. 设置数据留存期", "status": "planned", "detail": f"设为 `{desired['event_data_retention']}` (`resetUserDataOnNewActivity=true`)"})
        if desired["key_events"]:
            steps.append({"step": "4. 注册关键事件", "status": "planned", "detail": ", ".join(f"`{e}`" for e in desired["key_events"])})
        if desired["custom_dimensions"]:
            steps.append({"step": "5. 注册自定义维度", "status": "planned", "detail": ", ".join(f"`{d['parameterName']}`" for d in desired["custom_dimensions"])})

    # Optional MP secret creation
    if args.create_mp_secret:
        if args.apply and stream_name:
            mp_res, mp_api = client.create_mp_secret(stream_name, display_name=args.mp_secret_name)
            sec_val = str(mp_res.get("secretValue") or "")
            detail = f"已创建 MP 密钥 `{args.mp_secret_name}` ({mp_api}, value=`{mask_secret(sec_val)}`)"
            if args.push_cf_pages or args.push_cf_worker:
                push = push_secret_to_cloudflare(
                    secret_value=sec_val,
                    secret_name=args.cf_secret_name,
                    pages_project=args.push_cf_pages,
                    worker_name=args.push_cf_worker,
                )
                detail += f"；Cloudflare 推送 `{push['target']}`: {'✅ 成功' if push['ok'] else '❌ 失败: ' + push['stderr']}"
            steps.append({"step": "5.5 创建 MP 密钥", "status": "applied", "detail": detail})
        else:
            steps.append({"step": "5.5 创建 MP 密钥", "status": "planned", "detail": f"将在 Web 流上创建 MP 密钥 `{args.mp_secret_name}`"})

    # Step 6: Write back local registries
    if not args.no_write_registry:
        if args.apply and property_id:
            cs_changed = update_claude_seo_registry(claude_seo_path, domain=domain, property_id=property_id)
            arch_cfg = (templates.get("archetypes") or {}).get(desired["archetype"]) or {}
            st_changed = update_sites_registry(
                sites_path,
                domain=domain,
                archetype=desired["archetype"],
                stack=args.stack,
                repo=args.repo,
                measurement_id=measurement_id or None,
                stream_id=stream_id or None,
                goal_event=arch_cfg.get("default_goal_event"),
                key_events=desired["key_events"] or None,
                packs=desired["packs"] or None,
                create_if_missing=True,
            )
            written = []
            if cs_changed:
                written.append(str(claude_seo_path))
            if st_changed:
                written.append(str(sites_path))
            steps.append({
                "step": "6. 回写本地双文件台账",
                "status": "applied" if written else "ok",
                "detail": ("已更新 " + ", ".join(f"`{w}`" for w in written)) if written else "本地台账已是最新",
            })
        else:
            steps.append({
                "step": "6. 回写本地双文件台账",
                "status": "planned",
                "detail": f"将幂等回写 `{claude_seo_path}` 与 `{sites_path}`（不含任何密钥）",
            })

    manual_links = build_manual_link_urls(account_res, property_id) if property_id else {}
    res = {
        "command": "init",
        "apply": bool(args.apply),
        "domain": domain,
        "account": account_res,
        "property_id": property_id,
        "reused_property": reused_property,
        "existing_match_reason": match_reason,
        "measurement_id": measurement_id,
        "stream_id": stream_id,
        "desired": desired,
        "steps": steps,
        "warnings": warnings,
        "manual_links": manual_links,
    }
    if args.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_init_markdown(res))
    return 0, res


def run_create_mp_secret(
    client: GA4AdminClient,
    args: argparse.Namespace,
    sites_config: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    pid, meta = resolve_property_id(args.property, args.site, sites_config)
    domain = normalize_domain(args.site) if args.site else str(meta.get("domain") or f"properties/{pid}")

    streams = client.list_data_streams(pid)
    if args.stream_id:
        target_name = f"properties/{pid}/dataStreams/{args.stream_id.strip()}"
        ws = next((s for s in streams if s.get("name") == target_name), None)
        if not ws:
            raise ConfigError(f"在 properties/{pid} 中未找到数据流 {target_name}")
    else:
        ws = _pick_web_stream(streams, domain=domain if DOMAIN_RE.match(domain) else None)
        if not ws:
            raise ConfigError(f"properties/{pid} 下未找到 WEB_DATA_STREAM")

    stream_name = str(ws.get("name") or "")
    measurement_id = str((ws.get("webStreamData") or {}).get("measurementId") or "")
    existing, api_ver = client.list_mp_secrets_metadata(stream_name)

    if existing and not args.force:
        names = ", ".join(f"`{e['displayName']}`" for e in existing)
        res = {
            "command": "create-mp-secret",
            "apply": bool(args.apply),
            "domain": domain,
            "property_id": pid,
            "measurement_id": measurement_id,
            "stream_name": stream_name,
            "skipped": True,
            "existing_count": len(existing),
            "existing_display_names": [e["displayName"] for e in existing],
            "message": f"该数据流已存在 {len(existing)} 个 MP 密钥 ({names})；为避免重复创建已跳过（如需新建请加 --force）。",
        }
        if args.format == "json":
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"ℹ️ `{domain}` (`{measurement_id}`): {res['message']}")
        return 0, res

    if not args.apply:
        res = {
            "command": "create-mp-secret",
            "apply": False,
            "domain": domain,
            "property_id": pid,
            "measurement_id": measurement_id,
            "stream_name": stream_name,
            "display_name": args.display_name,
            "existing_count": len(existing),
            "api_hint": api_ver,
            "push_target": args.push_cf_pages or args.push_cf_worker or None,
        }
        if args.format == "json":
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            push_note = ""
            if args.push_cf_pages:
                push_note = f"，并无代理推送至 Cloudflare Pages `{args.push_cf_pages}` Secret `{args.cf_secret_name}`"
            elif args.push_cf_worker:
                push_note = f"，并无代理推送至 Cloudflare Worker `{args.push_cf_worker}` Secret `{args.cf_secret_name}`"
            print(
                f"📝 [dry-run] 将在 `{domain}` (`{measurement_id}`, `{stream_name}`) 创建 MP 密钥 "
                f"`{args.display_name}`{push_note}。追加 `--apply` 执行。"
            )
        return 0, res

    created, used_api = client.create_mp_secret(stream_name, display_name=args.display_name)
    secret_val = str(created.get("secretValue") or "")
    push_res = None
    if args.push_cf_pages or args.push_cf_worker:
        push_res = push_secret_to_cloudflare(
            secret_value=secret_val,
            secret_name=args.cf_secret_name,
            pages_project=args.push_cf_pages,
            worker_name=args.push_cf_worker,
        )

    res = {
        "command": "create-mp-secret",
        "apply": True,
        "domain": domain,
        "property_id": pid,
        "measurement_id": measurement_id,
        "stream_name": stream_name,
        "secret_resource": str(created.get("name") or ""),
        "display_name": args.display_name,
        "api_version": used_api,
        "secret_masked": mask_secret(secret_val),
        "cloudflare_push": push_res,
    }
    if args.print_secret:
        res["secret_value"] = secret_val

    if args.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"✅ 已在 `{domain}` (`{measurement_id}`) 创建 MP 密钥 `{args.display_name}` (`{used_api}`)")
        print(f"- **资源路径**：`{res['secret_resource']}`")
        if args.print_secret:
            print(f"- **Secret 值（请立即写入环境变量，切勿入库）**：`{secret_val}`")
        else:
            print(f"- **Secret 掩码**：`{res['secret_masked']}`（未写入任何本地文件；如需单次输出原文请加 `--print-secret` 或配合 `--push-cf-pages` 直接写入 Cloudflare）")
        if push_res:
            icon = "✅" if push_res["ok"] else "❌"
            print(f"- **Cloudflare 推送**：{icon} `{push_res['target']}` → `{push_res['secret_name']}`" + (f" ({push_res['stderr']})" if not push_res["ok"] else ""))
    return (0 if (push_res is None or push_res["ok"]) else 1), res


# ──────────────────────────────────────────────
# CLI Parser
# ──────────────────────────────────────────────

def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--sa-file", help="Service Account JSON path (defaults to ga4-admin-sa.json or claude-seo chain)")
    p.add_argument("--sites-config", help="Path to sites.json (default: ~/.config/site-ops/sites.json)")
    p.add_argument("--claude-seo-config", help="Path to google-api.json (default: ~/.config/claude-seo/google-api.json)")
    p.add_argument("--templates", help="Path to ga4-templates.json (default: seo-infra/config/ga4-templates.json)")
    p.add_argument("--no-proxy", action="store_true", help="Disable HTTP(S)_PROXY env vars for Google API requests")
    p.add_argument("--sleep-ms", type=int, default=350, help="Throttle delay between write requests in ms (default: 350)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format (default: markdown)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotent GA4 Admin API v1beta provisioner & multi-site auditor (dry-run by default)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # audit
    p_audit = sub.add_parser("audit", help="Read-only audit of GA4 properties against archetype templates")
    _add_common_args(p_audit)
    p_audit.add_argument("--site", help="Target domain in sites.json / google-api.json")
    p_audit.add_argument("--property", help="Target numeric GA4 Property ID")
    p_audit.add_argument("--all", action="store_true", help="Audit all active sites in sites.json (default when no --site/--property)")
    p_audit.add_argument("--pack", action="append", help="Additional template pack(s) to evaluate (comma-separated or repeatable)")
    p_audit.add_argument("--strict", action="store_true", help="Exit 1 if any gap or warning is found")

    # sync
    p_sync = sub.add_parser("sync", help="Idempotently sync retention, keyEvents, and customDimensions (dry-run default)")
    _add_common_args(p_sync)
    p_sync.add_argument("--site", help="Target domain")
    p_sync.add_argument("--property", help="Target numeric GA4 Property ID")
    p_sync.add_argument("--all", action="store_true", help="Sync all active sites in sites.json")
    p_sync.add_argument("--archetype", help="Override site archetype")
    p_sync.add_argument("--pack", action="append", help="Extra template pack(s), e.g. ab_experiment, pro_billing")
    p_sync.add_argument("--add-key-event", action="append", help="Extra keyEvent name(s) to ensure (comma-separated or repeatable)")
    p_sync.add_argument("--add-dim", action="append", help="Extra custom dimension(s): param or param:description")
    p_sync.add_argument("--retention", choices=list(VALID_RETENTIONS), help="Override target event data retention")
    p_sync.add_argument("--apply", action="store_true", help="Actually execute write calls (default is dry-run)")
    p_sync.add_argument("--no-write-registry", action="store_true", help="Do not backfill ga4_measurement_id/ga4_stream_id in sites.json")

    # init
    p_init = sub.add_parser("init", help="Idempotent 6-step GA4 setup for a new site (dry-run default)")
    _add_common_args(p_init)
    p_init.add_argument("--domain", required=True, help="Site primary domain (e.g. example.org)")
    p_init.add_argument("--archetype", required=True, help="Site archetype from config/ga4-templates.json")
    p_init.add_argument("--account", help="GA4 account ID (e.g. accounts/123456789 or 123456789; auto-detected if single account)")
    p_init.add_argument("--property", help="Existing GA4 property ID to reuse instead of creating a new one")
    p_init.add_argument("--display-name", help="Property & stream display name (default: normalized domain)")
    p_init.add_argument("--time-zone", help="Reporting time zone (default: Asia/Shanghai)")
    p_init.add_argument("--currency", help="Reporting currency code (default: USD)")
    p_init.add_argument("--repo", help="Local repository path to record in sites.json")
    p_init.add_argument("--stack", help="Tech stack label (e.g. astro-cf, nextjs-opennext-cf, tanstack-cf)")
    p_init.add_argument("--pack", action="append", help="Extra template pack(s)")
    p_init.add_argument("--add-key-event", action="append", help="Extra keyEvent name(s)")
    p_init.add_argument("--add-dim", action="append", help="Extra custom dimension(s): param or param:description")
    p_init.add_argument("--retention", choices=list(VALID_RETENTIONS), help="Override target event data retention")
    p_init.add_argument("--create-mp-secret", action="store_true", help="Also create a Measurement Protocol API secret")
    p_init.add_argument("--mp-secret-name", default="server-events-mp", help="Display name for created MP secret")
    p_init.add_argument("--push-cf-pages", help="Push created MP secret directly to Cloudflare Pages project via proxy-free wrangler")
    p_init.add_argument("--push-cf-worker", help="Push created MP secret directly to Cloudflare Worker via proxy-free wrangler")
    p_init.add_argument("--cf-secret-name", default="GA4_API_SECRET", help="Cloudflare secret name (default: GA4_API_SECRET)")
    p_init.add_argument("--apply", action="store_true", help="Actually execute write calls (default is dry-run)")
    p_init.add_argument("--no-write-registry", action="store_true", help="Skip updating google-api.json and sites.json")

    # create-mp-secret
    p_mp = sub.add_parser("create-mp-secret", help="Create a GA4 Measurement Protocol API secret (dry-run default)")
    _add_common_args(p_mp)
    p_mp.add_argument("--site", help="Target domain")
    p_mp.add_argument("--property", help="Target numeric GA4 Property ID")
    p_mp.add_argument("--stream-id", help="Specific numeric dataStream ID (auto-picks site's web stream if omitted)")
    p_mp.add_argument("--display-name", default="server-events-mp", help="Display name for the new MP secret")
    p_mp.add_argument("--force", action="store_true", help="Create even if the stream already has an MP secret")
    p_mp.add_argument("--push-cf-pages", help="Push created secret directly to Cloudflare Pages project via proxy-free wrangler")
    p_mp.add_argument("--push-cf-worker", help="Push created secret directly to Cloudflare Worker via proxy-free wrangler")
    p_mp.add_argument("--cf-secret-name", default="GA4_API_SECRET", help="Cloudflare secret name (default: GA4_API_SECRET)")
    p_mp.add_argument("--print-secret", action="store_true", help="Print raw secretValue once to stdout (otherwise masked)")
    p_mp.add_argument("--apply", action="store_true", help="Actually execute creation (default is dry-run)")

    return parser


def main(argv: list[str] | None = None, *, client: GA4AdminClient | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    sites_path = Path(args.sites_config).expanduser() if args.sites_config else DEFAULT_SITES_CONFIG
    cs_path = Path(args.claude_seo_config).expanduser() if args.claude_seo_config else DEFAULT_CLAUDE_SEO_CONFIG
    tpl_path = Path(args.templates).expanduser() if args.templates else DEFAULT_TEMPLATES_PATH

    try:
        templates = load_templates(tpl_path)
        sites_config = load_sites_config(
            config_path=str(sites_path),
            claude_seo_config_path=cs_path,
        )

        if client is None:
            cred_info, _cred_src = load_admin_credential_info(
                sa_file=args.sa_file,
                sites_config=sites_config,
            )
            # Request analytics.edit scope so MP secret metadata & write calls work seamlessly
            token = build_admin_access_token(
                cred_info,
                write_scope=True,
                no_proxy=bool(args.no_proxy),
            )
            client = GA4AdminClient(
                token,
                no_proxy=bool(args.no_proxy),
                sleep_ms=args.sleep_ms,
            )

        if args.command == "audit":
            code, _ = run_audit(client, args, sites_config, templates)
            return code
        if args.command == "sync":
            code, _ = run_sync(client, args, sites_config, templates, sites_path=sites_path)
            return code
        if args.command == "init":
            code, _ = run_init(
                client,
                args,
                sites_config,
                templates,
                sites_path=sites_path,
                claude_seo_path=cs_path,
            )
            return code
        if args.command == "create-mp-secret":
            code, _ = run_create_mp_secret(client, args, sites_config)
            return code
        raise ConfigError(f"未知命令: {args.command}")
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    except GA4ApiError as exc:
        print(f"GA4 Admin API 错误 (HTTP {exc.status_code}): {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"运行错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
