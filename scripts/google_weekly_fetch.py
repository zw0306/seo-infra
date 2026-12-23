#!/usr/bin/env python3
"""
google_weekly_fetch.py — Native pure-REST Google API collector for seo-infra weekly reports.

Replaces external upstream CLI wrappers (claude-seo) with direct HTTPS REST calls
using only `google-auth` + `requests` (zero gRPC / httplib2 / third-party CLI dependency):
  1. gsc-query   : Search Console Search Analytics API (overall or generativeAi, paginated)
  2. gsc-ai      : Dedicated GSC Generative AI report (web + webMultimodal, WoW + overall share)
  3. gsc-inspect : Search Console URL Inspection API batch check
  4. ga4-organic : GA4 Data API v1beta organic traffic daily + top landing pages
  5. pagespeed   : PageSpeed Insights API v5 Lighthouse scores & core lab metrics

All output JSON schemas are 100% backward-compatible with existing seo-infra archives
and downstream report generators (seo_weekly_summary.py, generate_weekly_markdown.py,
portfolio_dashboard.py).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ga4_ops_query import ConfigError, load_credential_info  # noqa: E402

GSC_READONLY_SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]
GA4_READONLY_SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

GSC_ANALYTICS_URL = "https://searchconsole.googleapis.com/webmasters/v3/sites/{site_url}/searchAnalytics/query"
GSC_INSPECT_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
GA4_RUN_REPORT_URL = "https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport"
PSI_API_URL = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"

GSC_MAX_PAGE_ROWS = 25000
GSC_MAX_TOTAL_ROWS = 100000
GSC_INSPECT_DAILY_LIMIT = 2000
GSC_GENERATIVE_AI_START = "2026-05-18"

VALID_GSC_DIMENSIONS = {
    "query",
    "page",
    "country",
    "device",
    "date",
    "hour",
    "searchAppearance",
}
GENERATIVE_AI_SEARCH_TYPES = {"web", "webMultimodal", "discover"}
SEARCH_TYPE_CANONICAL = {
    "web": "web",
    "image": "image",
    "video": "video",
    "news": "news",
    "discover": "discover",
    "googlenews": "googleNews",
    "google_news": "googleNews",
    "webmultimodal": "webMultimodal",
    "web_multimodal": "webMultimodal",
}
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class GoogleApiError(Exception):
    """Raised on non-2xx Google REST API responses."""

    def __init__(self, status_code: int, message: str, raw: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


def _redact_api_key(text: str, api_key: str | None = None) -> str:
    cleaned = re.sub(r"(key=)[^&\s\"']+", r"\1REDACTED", str(text))
    if api_key:
        cleaned = cleaned.replace(api_key, "REDACTED")
    return cleaned


def normalize_gsc_scope(scope: str | None) -> str | None:
    """Normalize optional GSC Search Analytics scope ('overall' or 'generativeAi')."""
    if scope is None:
        return None
    raw = str(scope).strip()
    if not raw:
        return None
    key = raw.lower().replace("-", "_")
    if key == "overall":
        return "overall"
    if key in ("generativeai", "generative_ai"):
        return "generativeAi"
    raise ValueError(
        f"Unsupported GSC scope '{scope}'. Accepted values: 'overall', 'generativeAi'."
    )


def normalize_search_type(search_type: str | None) -> str:
    raw = (search_type or "web").strip()
    key = raw.lower().replace("-", "_")
    if key not in SEARCH_TYPE_CANONICAL:
        raise ValueError(
            f"Unsupported GSC search_type '{search_type}'. "
            f"Accepted: {', '.join(sorted(set(SEARCH_TYPE_CANONICAL.values())))}."
        )
    return SEARCH_TYPE_CANONICAL[key]


def validate_gsc_query_args(
    dimensions: list[str],
    search_type: str,
    scope: str | None,
) -> tuple[list[str], str, str | None]:
    norm_scope = normalize_gsc_scope(scope)
    norm_type = normalize_search_type(search_type)
    clean_dims = [d.strip() for d in dimensions if d and d.strip()]
    invalid = sorted(set(clean_dims) - VALID_GSC_DIMENSIONS)
    if invalid:
        raise ValueError(f"Unsupported GSC dimensions: {', '.join(invalid)}")
    if len(clean_dims) != len(set(clean_dims)):
        raise ValueError("GSC dimensions cannot contain duplicates")
    if norm_scope == "generativeAi":
        if "query" in clean_dims:
            raise ValueError(
                "scope='generativeAi' cannot be grouped by 'query'. "
                "Supported dimensions: page, date, country, device (or empty for site totals)."
            )
        if norm_type not in GENERATIVE_AI_SEARCH_TYPES:
            raise ValueError(
                f"scope='generativeAi' does not support search_type='{norm_type}'. "
                "Supported search types: web, webMultimodal, discover."
            )
    return clean_dims, norm_type, norm_scope


def build_bearer_token(
    cred_info: dict[str, Any],
    scopes: list[str],
    no_proxy: bool = False,
) -> str:
    """Exchange Service Account or authorized_user JSON for an OAuth2 bearer token."""
    try:
        import requests
        from google.auth.transport.requests import Request
        from google.oauth2 import credentials as oauth_creds
        from google.oauth2 import service_account
    except ImportError as exc:
        raise ConfigError(
            f"缺少 Python 依赖 ({exc})。请安装: pip install google-auth requests"
        ) from exc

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


class GoogleRestClient:
    """Minimal pure-REST Google API client with exponential backoff retries."""

    def __init__(
        self,
        access_token: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 3,
        retry_backoff: float = 1.5,
        no_proxy: bool = False,
        session: Any | None = None,
        sleep_fn: Any = time.sleep,
    ):
        self.access_token = access_token
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.sleep_fn = sleep_fn
        if session is not None:
            self.session = session
        else:
            import requests

            self.session = requests.Session()
            if no_proxy:
                self.session.trust_env = False

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if extra:
            headers.update(extra)
        return headers

    def request_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        req_headers = self._headers(headers)
        req_timeout = timeout if timeout is not None else self.timeout
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                if method.upper() == "POST":
                    resp = self.session.post(
                        url, json=payload, params=params, headers=req_headers, timeout=req_timeout
                    )
                else:
                    resp = self.session.get(
                        url, params=params, headers=req_headers, timeout=req_timeout
                    )
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.sleep_fn(min(self.retry_backoff * (2**attempt), 30.0))
                    continue
                raise GoogleApiError(
                    0, f"HTTP request failed: {_redact_api_key(str(exc), api_key)}"
                ) from exc

            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                wait_sec = self.retry_backoff * (2**attempt)
                if retry_after:
                    try:
                        wait_sec = max(wait_sec, float(retry_after))
                    except ValueError:
                        pass
                self.sleep_fn(min(wait_sec, 30.0))
                continue

            if resp.status_code >= 400:
                detail = _redact_api_key(getattr(resp, "text", ""), api_key)
                try:
                    raw = resp.json()
                    msg = (raw.get("error") or {}).get("message") or detail
                except Exception:
                    raw = detail
                    msg = detail
                raise GoogleApiError(
                    resp.status_code,
                    f"HTTP {resp.status_code}: {_redact_api_key(str(msg), api_key)}",
                    raw=raw,
                )

            try:
                data = resp.json()
                return data if isinstance(data, dict) else {"data": data}
            except Exception as exc:
                raise GoogleApiError(
                    resp.status_code, f"Invalid JSON response: {exc}"
                ) from exc

        raise GoogleApiError(0, f"Request exhausted retries: {last_exc}")


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _pct_delta(curr: float | None, prev: float | None) -> float | None:
    if curr is None or prev is None or prev <= 0:
        return None
    return round((curr - prev) / prev * 100.0, 1)


def _share_pct(part: float, whole: float) -> float | None:
    if whole <= 0:
        return None
    return round((part / whole) * 100.0, 2)


def _totals_from_row(row: dict[str, Any], include_position: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "clicks": int(round(float(row.get("clicks", 0) or 0))),
        "impressions": int(round(float(row.get("impressions", 0) or 0))),
        "ctr": round(float(row.get("ctr", 0) or 0) * 100.0, 2),
    }
    if include_position:
        out["position"] = round(float(row.get("position", 0) or 0), 1)
    return out


def _compute_prev_window(start_date: str, end_date: str) -> tuple[str, str]:
    s = date.fromisoformat(start_date)
    e = date.fromisoformat(end_date)
    span_days = (e - s).days
    prev_end = s - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span_days)
    return prev_start.isoformat(), prev_end.isoformat()


def _gsc_query_raw(
    client: GoogleRestClient,
    site_url: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    encoded = urllib.parse.quote(site_url, safe="")
    url = GSC_ANALYTICS_URL.format(site_url=encoded)
    return client.request_json("POST", url, payload=body)


# ──────────────────────────────────────────────
# 1. GSC Search Analytics Query (drop-in for gsc.json)
# ──────────────────────────────────────────────

def fetch_gsc_query(
    client: GoogleRestClient,
    site_url: str,
    start_date: str,
    end_date: str,
    dimensions: list[str] | None = None,
    search_type: str = "web",
    scope: str | None = None,
    row_limit: int = GSC_MAX_TOTAL_ROWS,
    data_state: str = "final",
) -> dict[str, Any]:
    """Query GSC Search Analytics with auto-pagination and dimensionless site totals."""
    dims_in = ["query", "page"] if dimensions is None else list(dimensions)
    clean_dims, norm_type, norm_scope = validate_gsc_query_args(dims_in, search_type, scope)

    include_position = norm_scope != "generativeAi"
    empty_totals: dict[str, Any] = {"clicks": 0, "impressions": 0, "ctr": 0.0}
    if include_position:
        empty_totals["position"] = 0.0

    result: dict[str, Any] = {
        "property": site_url,
        "date_range": {"start": start_date, "end": end_date},
        "rows": [],
        "totals": dict(empty_totals),
        "totals_source": None,
        "totals_complete": False,
        "quick_wins": [],
        "warnings": [],
        "row_count": 0,
        "error": None,
    }
    if norm_scope:
        result["scope"] = norm_scope
    if norm_type != "web":
        result["search_type"] = norm_type

    total_cap = min(max(1, int(row_limit)), GSC_MAX_TOTAL_ROWS)
    if row_limit > GSC_MAX_TOTAL_ROWS:
        result["warnings"].append(
            f"Requested row limit {row_limit:,} was capped at {GSC_MAX_TOTAL_ROWS:,}."
        )

    base_body: dict[str, Any] = {
        "startDate": start_date,
        "endDate": end_date,
        "dimensions": clean_dims,
        "type": norm_type,
        "dataState": data_state,
    }
    if norm_scope:
        base_body["scope"] = norm_scope

    all_rows: list[dict[str, Any]] = []
    start_row = 0

    try:
        while len(all_rows) < total_cap:
            remaining = total_cap - len(all_rows)
            page_size = min(remaining, GSC_MAX_PAGE_ROWS)
            body = dict(base_body, startRow=start_row, rowLimit=page_size)
            resp = _gsc_query_raw(client, site_url, body)
            rows = resp.get("rows") or []
            all_rows.extend(rows[:remaining])
            if len(rows) < page_size or len(all_rows) >= total_cap or not clean_dims:
                break
            start_row += len(rows)
    except GoogleApiError as exc:
        if exc.status_code == 403:
            result["error"] = (
                f"Permission denied for property '{site_url}'. "
                "Ensure the service account has access in Google Search Console."
            )
        elif exc.status_code == 404:
            result["error"] = f"Property '{site_url}' not found in Search Console."
        else:
            result["error"] = f"GSC API error: {exc}"
        return result

    row_clicks_sum = 0
    row_impr_sum = 0
    for row in all_rows:
        keys = row.get("keys") or []
        clicks = int(round(float(row.get("clicks", 0) or 0)))
        impressions = int(round(float(row.get("impressions", 0) or 0)))
        ctr_pct = round(float(row.get("ctr", 0) or 0) * 100.0, 2)
        entry: dict[str, Any] = {
            "keys": keys,
            "clicks": clicks,
            "impressions": impressions,
            "ctr": ctr_pct,
        }
        if include_position and "position" in row:
            entry["position"] = round(float(row.get("position", 0) or 0), 1)
        elif include_position:
            entry["position"] = 0.0
        for idx, dim in enumerate(clean_dims):
            if idx < len(keys):
                entry[dim] = keys[idx]
        result["rows"].append(entry)
        row_clicks_sum += clicks
        row_impr_sum += impressions

    result["row_count"] = len(all_rows)

    # Dimensionless site-wide totals (avoids rare-query anonymization undercount)
    if not clean_dims:
        result["totals"] = (
            _totals_from_row(all_rows[0], include_position=include_position)
            if all_rows
            else dict(empty_totals)
        )
        result["totals_source"] = "dimensionless_query"
        result["totals_complete"] = True
    else:
        totals_body = dict(base_body, dimensions=[], rowLimit=1)
        try:
            t_resp = _gsc_query_raw(client, site_url, totals_body)
            t_rows = t_resp.get("rows") or []
            result["totals"] = (
                _totals_from_row(t_rows[0], include_position=include_position)
                if t_rows
                else dict(empty_totals)
            )
            result["totals_source"] = "dimensionless_aggregate"
            result["totals_complete"] = True
        except GoogleApiError:
            result["totals"]["clicks"] = row_clicks_sum
            result["totals"]["impressions"] = row_impr_sum
            if row_impr_sum > 0:
                result["totals"]["ctr"] = round((row_clicks_sum / row_impr_sum) * 100.0, 2)
            result["totals_source"] = "partial_row_sum"
            result["warnings"].append(
                "The dimensionless totals query failed; totals reflect returned rows only."
            )

    if "query" in clean_dims and include_position:
        by_impr = sorted(all_rows, key=lambda r: float(r.get("impressions", 0) or 0), reverse=True)
        for row in by_impr[:200]:
            pos = float(row.get("position", 0) or 0)
            impr = int(round(float(row.get("impressions", 0) or 0)))
            if 4.0 <= pos <= 10.0 and impr > 50:
                result["quick_wins"].append({
                    "keys": row.get("keys") or [],
                    "position": round(pos, 1),
                    "impressions": impr,
                    "clicks": int(round(float(row.get("clicks", 0) or 0))),
                    "ctr": round(float(row.get("ctr", 0) or 0) * 100.0, 2),
                    "opportunity": "Position 4-10 with high impressions -- small ranking improvement yields significant traffic gain",
                })
        result["quick_wins"] = result["quick_wins"][:20]

    return result


# ──────────────────────────────────────────────
# 2. GSC Generative AI Weekly Report (web + webMultimodal)
# ──────────────────────────────────────────────

def _query_ai_totals(
    client: GoogleRestClient,
    site_url: str,
    start_date: str,
    end_date: str,
    search_type: str = "web",
    scope: str | None = "generativeAi",
    data_state: str = "final",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "startDate": start_date,
        "endDate": end_date,
        "dimensions": [],
        "type": search_type,
        "rowLimit": 1,
        "dataState": data_state,
    }
    if scope:
        body["scope"] = scope
    resp = _gsc_query_raw(client, site_url, body)
    rows = resp.get("rows") or []
    if not rows:
        return {"clicks": 0, "impressions": 0, "ctr": 0.0}
    return _totals_from_row(rows[0], include_position=False)


def _query_ai_breakdown(
    client: GoogleRestClient,
    site_url: str,
    start_date: str,
    end_date: str,
    dimension: str,
    search_type: str = "web",
    row_limit: int = 20,
    data_state: str = "final",
) -> list[dict[str, Any]]:
    body = {
        "startDate": start_date,
        "endDate": end_date,
        "dimensions": [dimension],
        "type": search_type,
        "scope": "generativeAi",
        "rowLimit": row_limit,
        "dataState": data_state,
    }
    resp = _gsc_query_raw(client, site_url, body)
    out: list[dict[str, Any]] = []
    for row in resp.get("rows") or []:
        keys = row.get("keys") or []
        if not keys:
            continue
        out.append({
            dimension: keys[0],
            "clicks": int(round(float(row.get("clicks", 0) or 0))),
            "impressions": int(round(float(row.get("impressions", 0) or 0))),
            "ctr": round(float(row.get("ctr", 0) or 0) * 100.0, 2),
        })
    return out


def fetch_gsc_ai_report(
    client: GoogleRestClient,
    site_url: str,
    start_date: str,
    end_date: str,
    prev_start_date: str | None = None,
    prev_end_date: str | None = None,
    overall_this: dict[str, Any] | None = None,
    overall_prev: dict[str, Any] | None = None,
    data_state: str = "final",
    top_pages_limit: int = 20,
    mm_pages_limit: int = 10,
) -> dict[str, Any]:
    """Fetch weekly GSC Generative AI metrics for both `web` and `webMultimodal`."""
    if not prev_start_date or not prev_end_date:
        prev_start_date, prev_end_date = _compute_prev_window(start_date, end_date)

    warnings: list[str] = []
    if start_date < GSC_GENERATIVE_AI_START:
        warnings.append(
            f"GSC generativeAi data begins on {GSC_GENERATIVE_AI_START}; "
            f"requested start_date {start_date} predates availability."
        )

    result: dict[str, Any] = {
        "property": site_url,
        "scope": "generativeAi",
        "included_in_overall": True,
        "note": (
            "Google Search Console generativeAi (AI Overviews / AI Mode) performance is already "
            "included inside overall totals; treat as an isolated segment and do not add on top of overall."
        ),
        "date_range": {"start": start_date, "end": end_date},
        "prev_date_range": {"start": prev_start_date, "end": prev_end_date},
        "overall": None,
        "web": None,
        "web_multimodal": None,
        "warnings": warnings,
        "error": None,
    }

    try:
        # Overall denominators (reuse already-fetched gsc.json totals when provided)
        if overall_this and "clicks" in overall_this and "impressions" in overall_this:
            ov_curr = {
                "clicks": int(round(float(overall_this.get("clicks") or 0))),
                "impressions": int(round(float(overall_this.get("impressions") or 0))),
                "ctr": round(float(overall_this.get("ctr") or 0), 2),
            }
        else:
            ov_curr = _query_ai_totals(client, site_url, start_date, end_date, search_type="web", scope=None, data_state=data_state)

        if overall_prev and "clicks" in overall_prev and "impressions" in overall_prev:
            ov_prev = {
                "clicks": int(round(float(overall_prev.get("clicks") or 0))),
                "impressions": int(round(float(overall_prev.get("impressions") or 0))),
                "ctr": round(float(overall_prev.get("ctr") or 0), 2),
            }
        else:
            ov_prev = _query_ai_totals(client, site_url, prev_start_date, prev_end_date, search_type="web", scope=None, data_state=data_state)

        result["overall"] = {
            "clicks": ov_curr["clicks"],
            "impressions": ov_curr["impressions"],
            "ctr": ov_curr["ctr"],
            "prev_clicks": ov_prev["clicks"],
            "prev_impressions": ov_prev["impressions"],
        }

        # Web Generative AI
        web_curr = _query_ai_totals(client, site_url, start_date, end_date, search_type="web", scope="generativeAi", data_state=data_state)
        web_prev = _query_ai_totals(client, site_url, prev_start_date, prev_end_date, search_type="web", scope="generativeAi", data_state=data_state)
        web_devices = _query_ai_breakdown(client, site_url, start_date, end_date, "device", search_type="web", row_limit=10, data_state=data_state)
        web_pages = _query_ai_breakdown(client, site_url, start_date, end_date, "page", search_type="web", row_limit=top_pages_limit, data_state=data_state)
        web_prev_pages = (
            _query_ai_breakdown(client, site_url, prev_start_date, prev_end_date, "page", search_type="web", row_limit=200, data_state=data_state)
            if web_pages
            else []
        )
        prev_page_clicks = {p["page"]: p["clicks"] for p in web_prev_pages}
        for p in web_pages:
            pc = prev_page_clicks.get(p["page"], 0)
            p["prev_clicks"] = pc
            p["clicks_diff"] = p["clicks"] - pc

        web_daily = _query_ai_breakdown(client, site_url, start_date, end_date, "date", search_type="web", row_limit=31, data_state=data_state)

        result["web"] = {
            "clicks": web_curr["clicks"],
            "impressions": web_curr["impressions"],
            "ctr": web_curr["ctr"],
            "prev_clicks": web_prev["clicks"],
            "prev_impressions": web_prev["impressions"],
            "prev_ctr": web_prev["ctr"],
            "clicks_delta_pct": _pct_delta(web_curr["clicks"], web_prev["clicks"]),
            "impressions_delta_pct": _pct_delta(web_curr["impressions"], web_prev["impressions"]),
            "share_of_overall_clicks_pct": _share_pct(web_curr["clicks"], ov_curr["clicks"]),
            "share_of_overall_impressions_pct": _share_pct(web_curr["impressions"], ov_curr["impressions"]),
            "prev_share_of_overall_clicks_pct": _share_pct(web_prev["clicks"], ov_prev["clicks"]),
            "by_device": web_devices,
            "top_pages": web_pages,
            "daily": web_daily,
        }

        # Web Multimodal Generative AI (tracked separately from web)
        try:
            mm_curr = _query_ai_totals(client, site_url, start_date, end_date, search_type="webMultimodal", scope="generativeAi", data_state=data_state)
            mm_prev = _query_ai_totals(client, site_url, prev_start_date, prev_end_date, search_type="webMultimodal", scope="generativeAi", data_state=data_state)
            mm_pages = (
                _query_ai_breakdown(client, site_url, start_date, end_date, "page", search_type="webMultimodal", row_limit=mm_pages_limit, data_state=data_state)
                if (mm_curr["clicks"] > 0 or mm_curr["impressions"] > 0)
                else []
            )
            result["web_multimodal"] = {
                "clicks": mm_curr["clicks"],
                "impressions": mm_curr["impressions"],
                "ctr": mm_curr["ctr"],
                "prev_clicks": mm_prev["clicks"],
                "prev_impressions": mm_prev["impressions"],
                "prev_ctr": mm_prev["ctr"],
                "clicks_delta_pct": _pct_delta(mm_curr["clicks"], mm_prev["clicks"]),
                "impressions_delta_pct": _pct_delta(mm_curr["impressions"], mm_prev["impressions"]),
                "top_pages": mm_pages,
            }
        except GoogleApiError as mm_exc:
            result["warnings"].append(f"webMultimodal query failed (non-fatal): {mm_exc}")
            result["web_multimodal"] = None

    except GoogleApiError as exc:
        result["error"] = f"GSC generativeAi API error: {exc}"

    return result


# ──────────────────────────────────────────────
# 3. GSC URL Inspection Batch (drop-in for inspection.json)
# ──────────────────────────────────────────────

def inspect_single_url(
    client: GoogleRestClient,
    url: str,
    site_url: str,
    language_code: str = "en",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "url": url,
        "property": site_url,
        "index_status": None,
        "crawl_info": None,
        "canonical": None,
        "mobile_usability": None,
        "rich_results": None,
        "verdict": None,
        "error": None,
    }
    try:
        resp = client.request_json(
            "POST",
            GSC_INSPECT_URL,
            payload={
                "inspectionUrl": url,
                "siteUrl": site_url,
                "languageCode": language_code,
            },
        )
    except GoogleApiError as exc:
        out["error"] = str(exc)
        return out

    ir = resp.get("inspectionResult") or {}
    idx = ir.get("indexStatusResult") or {}
    if idx:
        out["verdict"] = idx.get("verdict")
        out["index_status"] = {
            "verdict": idx.get("verdict"),
            "coverage_state": idx.get("coverageState"),
            "robots_txt_state": idx.get("robotsTxtState"),
            "indexing_state": idx.get("indexingState"),
            "page_fetch_state": idx.get("pageFetchState"),
            "last_crawl_time": idx.get("lastCrawlTime"),
            "crawled_as": idx.get("crawledAs"),
            "referring_urls": idx.get("referringUrls") or [],
        }
        g_canon = idx.get("googleCanonical")
        u_canon = idx.get("userCanonical")
        out["canonical"] = {
            "google_canonical": g_canon,
            "user_canonical": u_canon,
            "match": (g_canon == u_canon) if (g_canon and u_canon) else None,
        }

    rr = ir.get("richResultsResult") or {}
    if rr:
        out["rich_results"] = {
            "verdict": rr.get("verdict"),
            "detected_items": [
                {
                    "type": item.get("richResultType"),
                    "items": [
                        {"name": sub.get("name"), "issues": sub.get("issues") or []}
                        for sub in (item.get("items") or [])
                    ],
                }
                for item in (rr.get("detectedItems") or [])
            ],
        }
    return out


def fetch_gsc_inspect_batch(
    client: GoogleRestClient,
    urls: list[str],
    site_url: str,
    delay: float = 0.5,
    language_code: str = "en",
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    clean_urls = [u.strip() for u in urls if u and u.strip()]
    result: dict[str, Any] = {
        "property": site_url,
        "requested_total": len(clean_urls),
        "total": 0,
        "results": [],
        "summary": {"pass": 0, "fail": 0, "neutral": 0, "error": 0},
        "error": None,
    }
    if len(clean_urls) > GSC_INSPECT_DAILY_LIMIT:
        result["error"] = (
            f"Batch size ({len(clean_urls)}) exceeds daily limit ({GSC_INSPECT_DAILY_LIMIT})."
        )
        clean_urls = clean_urls[:GSC_INSPECT_DAILY_LIMIT]

    result["total"] = len(clean_urls)
    for i, url in enumerate(clean_urls):
        item = inspect_single_url(client, url, site_url, language_code=language_code)
        result["results"].append(item)
        if item.get("error"):
            result["summary"]["error"] += 1
        elif item.get("verdict") == "PASS":
            result["summary"]["pass"] += 1
        elif item.get("verdict") == "FAIL":
            result["summary"]["fail"] += 1
        else:
            result["summary"]["neutral"] += 1
        if i < len(clean_urls) - 1 and delay > 0:
            sleep_fn(delay)

    return result


# ──────────────────────────────────────────────
# 4. GA4 Organic Traffic Report (drop-in for ga4.json & ga4_14d.json)
# ──────────────────────────────────────────────

def _normalize_ga4_property_id(property_id: str) -> str:
    pid = str(property_id).strip()
    if pid.startswith("properties/"):
        pid = pid[len("properties/"):]
    return pid


def fetch_ga4_organic(
    client: GoogleRestClient,
    property_id: str,
    days: int = 7,
    limit: int = 50,
    today: date | None = None,
) -> dict[str, Any]:
    """Fetch GA4 Organic Search daily series and top landing pages via REST API."""
    numeric_id = _normalize_ga4_property_id(property_id)
    ref_today = today or date.today()
    start_str = (ref_today - timedelta(days=days)).isoformat()
    end_str = (ref_today - timedelta(days=1)).isoformat()

    result: dict[str, Any] = {
        "property": f"properties/{numeric_id}",
        "report": "organic_traffic",
        "date_range": {"start": start_str, "end": end_str},
        "totals": {"sessions": 0, "users": 0, "pageviews": 0, "avg_daily_sessions": 0.0},
        "daily_data": [],
        "top_pages": [],
        "quota_tokens_used": None,
        "error": None,
    }

    url = GA4_RUN_REPORT_URL.format(property_id=numeric_id)
    organic_filter = {
        "filter": {
            "fieldName": "sessionDefaultChannelGroup",
            "stringFilter": {"matchType": "EXACT", "value": "Organic Search"},
        }
    }

    daily_payload = {
        "dateRanges": [{"startDate": start_str, "endDate": end_str}],
        "dimensions": [{"name": "date"}],
        "metrics": [
            {"name": "sessions"},
            {"name": "totalUsers"},
            {"name": "screenPageViews"},
            {"name": "bounceRate"},
            {"name": "averageSessionDuration"},
            {"name": "engagementRate"},
        ],
        "dimensionFilter": organic_filter,
        "orderBys": [{"dimension": {"dimensionName": "date"}, "desc": False}],
        "limit": str(days + 5),
        "returnPropertyQuota": True,
    }

    try:
        daily_resp = client.request_json("POST", url, payload=daily_payload)
    except GoogleApiError as exc:
        result["error"] = f"GA4 API error: {exc}"
        return result

    for row in daily_resp.get("rows") or []:
        dims = row.get("dimensionValues") or []
        mets = row.get("metricValues") or []
        if not dims or len(mets) < 6:
            continue
        result["daily_data"].append({
            "date": dims[0].get("value", ""),
            "sessions": int(float(mets[0].get("value") or 0)),
            "users": int(float(mets[1].get("value") or 0)),
            "pageviews": int(float(mets[2].get("value") or 0)),
            "bounce_rate": round(float(mets[3].get("value") or 0) * 100.0, 1),
            "avg_session_duration": round(float(mets[4].get("value") or 0), 1),
            "engagement_rate": round(float(mets[5].get("value") or 0) * 100.0, 1),
        })

    pq = daily_resp.get("propertyQuota")
    if isinstance(pq, dict):
        result["quota_tokens_used"] = {
            "daily_consumed": (pq.get("tokensPerDay") or {}).get("consumed"),
            "daily_remaining": (pq.get("tokensPerDay") or {}).get("remaining"),
            "hourly_consumed": (pq.get("tokensPerHour") or {}).get("consumed"),
            "hourly_remaining": (pq.get("tokensPerHour") or {}).get("remaining"),
        }

    pages_payload = {
        "dateRanges": [{"startDate": start_str, "endDate": end_str}],
        "dimensions": [{"name": "landingPage"}],
        "metrics": [
            {"name": "sessions"},
            {"name": "totalUsers"},
            {"name": "screenPageViews"},
            {"name": "bounceRate"},
            {"name": "engagementRate"},
        ],
        "dimensionFilter": organic_filter,
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": str(limit),
    }
    try:
        pages_resp = client.request_json("POST", url, payload=pages_payload)
        for row in pages_resp.get("rows") or []:
            dims = row.get("dimensionValues") or []
            mets = row.get("metricValues") or []
            if not dims or len(mets) < 5:
                continue
            result["top_pages"].append({
                "landing_page": dims[0].get("value", ""),
                "sessions": int(float(mets[0].get("value") or 0)),
                "users": int(float(mets[1].get("value") or 0)),
                "pageviews": int(float(mets[2].get("value") or 0)),
                "bounce_rate": round(float(mets[3].get("value") or 0) * 100.0, 1),
                "engagement_rate": round(float(mets[4].get("value") or 0) * 100.0, 1),
            })
    except GoogleApiError as exc:
        result["pages_error"] = f"Error fetching top pages: {exc}"

    if result["daily_data"]:
        tot_s = sum(d["sessions"] for d in result["daily_data"])
        tot_u = sum(d["users"] for d in result["daily_data"])
        tot_pv = sum(d["pageviews"] for d in result["daily_data"])
        result["totals"] = {
            "sessions": tot_s,
            "users": tot_u,
            "pageviews": tot_pv,
            "avg_daily_sessions": round(tot_s / len(result["daily_data"]), 1),
        }

    return result


# ──────────────────────────────────────────────
# 5. PageSpeed Insights v5 (drop-in for pagespeed.json)
# ──────────────────────────────────────────────

def fetch_pagespeed(
    client: GoogleRestClient,
    url: str,
    strategies: list[str] | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Fetch PageSpeed Insights Lighthouse scores and core lab metrics."""
    strat_list = [s.strip().lower() for s in (strategies or ["mobile"]) if s.strip()]
    key = api_key if api_key is not None else os.environ.get("GOOGLE_API_KEY", "").strip()
    headers = {"x-goog-api-key": key} if key else None

    result: dict[str, Any] = {
        "url": url,
        "psi": {},
        "lighthouse_scores": {},
        "performance_score": None,
        "error": None,
    }

    lab_audit_ids = [
        "first-contentful-paint",
        "largest-contentful-paint",
        "total-blocking-time",
        "cumulative-layout-shift",
        "speed-index",
        "interactive",
    ]

    errors: list[str] = []
    for strat in strat_list:
        params: dict[str, Any] = {
            "url": url,
            "strategy": strat.upper(),
            "category": ["PERFORMANCE", "ACCESSIBILITY", "BEST_PRACTICES", "SEO"],
        }
        entry: dict[str, Any] = {
            "url": url,
            "strategy": strat,
            "lighthouse_version": None,
            "lighthouse_scores": {},
            "lab_metrics": {},
            "error": None,
        }
        try:
            data = client.request_json(
                "GET", PSI_API_URL, params=params, headers=headers, timeout=120.0, api_key=key
            )
            lr = data.get("lighthouseResult") or {}
            entry["lighthouse_version"] = lr.get("lighthouseVersion")
            for cat_key, cat_data in (lr.get("categories") or {}).items():
                score = (cat_data or {}).get("score")
                if score is not None:
                    entry["lighthouse_scores"][cat_key] = round(float(score) * 100)
            audits = lr.get("audits") or {}
            for audit_id in lab_audit_ids:
                audit = audits.get(audit_id) or {}
                if audit.get("numericValue") is not None:
                    entry["lab_metrics"][audit_id] = {
                        "value": audit["numericValue"],
                        "display": audit.get("displayValue", ""),
                        "score": audit.get("score"),
                    }
        except GoogleApiError as exc:
            entry["error"] = str(exc)
            errors.append(f"{strat}: {exc}")
        result["psi"][strat] = entry

    primary = result["psi"].get("mobile") or (
        next(iter(result["psi"].values())) if result["psi"] else {}
    )
    if primary.get("lighthouse_scores"):
        result["lighthouse_scores"] = dict(primary["lighthouse_scores"])
        result["performance_score"] = primary["lighthouse_scores"].get("performance")

    if errors and not result["lighthouse_scores"]:
        result["error"] = "; ".join(errors)

    return result


# ──────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────

def _make_client(scopes: list[str], sa_file: str | None, no_proxy: bool) -> GoogleRestClient:
    cred_info, _src = load_credential_info(sa_file=sa_file)
    token = build_bearer_token(cred_info, scopes=scopes, no_proxy=no_proxy)
    return GoogleRestClient(access_token=token, no_proxy=no_proxy)


def _write_output(data: dict[str, Any], out_path: str | None) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


def _read_overall_totals(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and not raw.get("error") and isinstance(raw.get("totals"), dict):
            return raw["totals"]
    except Exception:
        return None
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Native pure-REST Google API collector for seo-infra weekly reports"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # gsc-query
    p_gsc = sub.add_parser("gsc-query", help="Query GSC Search Analytics (overall or generativeAi)")
    p_gsc.add_argument("-p", "--property", required=True, help="GSC property (e.g. sc-domain:example.com)")
    p_gsc.add_argument("--start-date", required=True, help="Start date YYYY-MM-DD")
    p_gsc.add_argument("--end-date", required=True, help="End date YYYY-MM-DD")
    p_gsc.add_argument("--dimensions", default="query,page", help="Comma-separated dimensions (empty for totals)")
    p_gsc.add_argument("--search-type", default="web", help="web | webMultimodal | discover | image | video | news | googleNews")
    p_gsc.add_argument("--scope", default=None, help="Optional scope: overall | generativeAi")
    p_gsc.add_argument("--row-limit", type=int, default=GSC_MAX_TOTAL_ROWS, help="Max total rows (cap 100000)")
    p_gsc.add_argument("--data-state", default="final", choices=["final", "all"])
    p_gsc.add_argument("--sa-file", default=None)
    p_gsc.add_argument("--no-proxy", action="store_true")
    p_gsc.add_argument("--out", default=None, help="Optional output JSON path (defaults to stdout)")

    # gsc-ai
    p_ai = sub.add_parser("gsc-ai", help="Fetch weekly GSC Generative AI report (web + webMultimodal)")
    p_ai.add_argument("-p", "--property", required=True, help="GSC property (e.g. sc-domain:example.com)")
    p_ai.add_argument("--start-date", required=True, help="This week start date YYYY-MM-DD")
    p_ai.add_argument("--end-date", required=True, help="This week end date YYYY-MM-DD")
    p_ai.add_argument("--prev-start-date", default=None, help="Previous week start date (auto-inferred if omitted)")
    p_ai.add_argument("--prev-end-date", default=None, help="Previous week end date (auto-inferred if omitted)")
    p_ai.add_argument("--overall-gsc-json", default=None, help="Existing this-week gsc.json to reuse overall totals")
    p_ai.add_argument("--prev-overall-gsc-json", default=None, help="Existing last-week gsc_last.json to reuse overall totals")
    p_ai.add_argument("--data-state", default="final", choices=["final", "all"])
    p_ai.add_argument("--top-pages", type=int, default=20)
    p_ai.add_argument("--sa-file", default=None)
    p_ai.add_argument("--no-proxy", action="store_true")
    p_ai.add_argument("--out", default=None)

    # gsc-inspect
    p_ins = sub.add_parser("gsc-inspect", help="Batch inspect URLs via GSC URL Inspection API")
    p_ins.add_argument("-s", "--property", required=True, help="GSC property (e.g. sc-domain:example.com)")
    p_ins.add_argument("--batch", required=True, help="Text file with one URL per line")
    p_ins.add_argument("--delay", type=float, default=0.5, help="Delay seconds between requests")
    p_ins.add_argument("--language", default="en")
    p_ins.add_argument("--sa-file", default=None)
    p_ins.add_argument("--no-proxy", action="store_true")
    p_ins.add_argument("--out", default=None)

    # ga4-organic
    p_ga4 = sub.add_parser("ga4-organic", help="Fetch GA4 Organic Search daily + top pages report")
    p_ga4.add_argument("--property", required=True, help="GA4 property ID (e.g. properties/123456 or 123456)")
    p_ga4.add_argument("--days", type=int, default=7, help="Lookback days ending yesterday")
    p_ga4.add_argument("--limit", type=int, default=50, help="Top landing pages limit")
    p_ga4.add_argument("--sa-file", default=None)
    p_ga4.add_argument("--no-proxy", action="store_true")
    p_ga4.add_argument("--out", default=None)

    # pagespeed
    p_psi = sub.add_parser("pagespeed", help="Fetch PageSpeed Insights v5 scores")
    p_psi.add_argument("url", help="Target page URL (e.g. https://example.com/)")
    p_psi.add_argument("--strategies", default="mobile", help="Comma-separated strategies: mobile,desktop")
    p_psi.add_argument("--api-key", default=None, help="Optional Google API key (defaults to GOOGLE_API_KEY env)")
    p_psi.add_argument("--no-proxy", action="store_true")
    p_psi.add_argument("--out", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "gsc-query":
            dims = [d.strip() for d in args.dimensions.split(",") if d.strip()]
            client = _make_client(GSC_READONLY_SCOPES, args.sa_file, args.no_proxy)
            data = fetch_gsc_query(
                client=client,
                site_url=args.property,
                start_date=args.start_date,
                end_date=args.end_date,
                dimensions=dims,
                search_type=args.search_type,
                scope=args.scope,
                row_limit=args.row_limit,
                data_state=args.data_state,
            )
            _write_output(data, args.out)
            return 1 if data.get("error") else 0

        if args.command == "gsc-ai":
            client = _make_client(GSC_READONLY_SCOPES, args.sa_file, args.no_proxy)
            data = fetch_gsc_ai_report(
                client=client,
                site_url=args.property,
                start_date=args.start_date,
                end_date=args.end_date,
                prev_start_date=args.prev_start_date,
                prev_end_date=args.prev_end_date,
                overall_this=_read_overall_totals(args.overall_gsc_json),
                overall_prev=_read_overall_totals(args.prev_overall_gsc_json),
                data_state=args.data_state,
                top_pages_limit=args.top_pages,
            )
            _write_output(data, args.out)
            return 1 if data.get("error") else 0

        if args.command == "gsc-inspect":
            batch_path = Path(args.batch)
            if not batch_path.is_file():
                print(f"Error: batch file not found: {batch_path}", file=sys.stderr)
                return 2
            urls = [ln.strip() for ln in batch_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            client = _make_client(GSC_READONLY_SCOPES, args.sa_file, args.no_proxy)
            data = fetch_gsc_inspect_batch(
                client=client,
                urls=urls,
                site_url=args.property,
                delay=args.delay,
                language_code=args.language,
            )
            _write_output(data, args.out)
            return 0

        if args.command == "ga4-organic":
            client = _make_client(GA4_READONLY_SCOPES, args.sa_file, args.no_proxy)
            data = fetch_ga4_organic(
                client=client,
                property_id=args.property,
                days=args.days,
                limit=args.limit,
            )
            _write_output(data, args.out)
            return 1 if data.get("error") else 0

        if args.command == "pagespeed":
            strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
            client = GoogleRestClient(access_token=None, no_proxy=args.no_proxy)
            data = fetch_pagespeed(
                client=client,
                url=args.url,
                strategies=strategies,
                api_key=args.api_key,
            )
            _write_output(data, args.out)
            return 1 if data.get("error") else 0

    except (ConfigError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
