#!/usr/bin/env python3
"""
portfolio_dashboard.py — Read-only Multi-Site Static Portfolio Dashboard Generator.

Responsibility:
  Aggregates existing local data across all registered sites (default registry:
  ~/.config/site-ops/sites.json merged with ~/.config/claude-seo/google-api.json)
  into a single self-contained, offline-ready HTML page (or JSON / Markdown):
    1. Google Search Status Dashboard algorithm window (via check_google_status.py)
    2. Cross-site ops-log.md pending/overdue review & follow-up checkpoints
    3. Per-site weekly health table from each repo's latest reports/archive/YYYY-MM-DD/
       (GSC + WoW delta, GA4 Ops + engagement + AI referrals + core funnel + promo CTR,
       URL inspection pass/total, archive freshness, workflow coverage, P0/P1 anomalies)
    4. Optional backlink-platform SQLite counts (read-only mode=ro, integers only)
    5. Optional manual revenue ledger (~/.config/site-ops/revenue.json)

  Strictly read-only over all inputs; never mutates any repo, config, or DB.
  Default output path is ~/.config/site-ops/portfolio.html so real site metrics are
  never written into the public seo-infra repository by accident.

Examples:
  python3 scripts/portfolio_dashboard.py --backlinks-db ~/Documents/GitHub/backlink-auto/backlink-platform/data/backlinks.db --repos-dir ~/Documents/GitHub
  python3 scripts/portfolio_dashboard.py --no-network --format markdown
  python3 scripts/portfolio_dashboard.py --out ~/.config/site-ops/portfolio.html --open
"""

from __future__ import annotations

import argparse
import html
import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from check_google_status import evaluate_window, fetch_incidents  # noqa: E402
from ga4_ops_query import DEFAULT_CLAUDE_SEO_CONFIG, normalize_domain  # noqa: E402
from ops_anomalies import detect_ops_anomalies  # noqa: E402
from ops_log_reminders import scan_repo_ops_logs  # noqa: E402
from site_registry import (  # noqa: E402
    DATE_DIR_RE,
    RegistryError,
    audit_registry,
    load_raw_registry,
    resolve_registry_path,
)

DEFAULT_OUTPUT_HTML = Path.home() / ".config" / "site-ops" / "portfolio.html"
DEFAULT_REVENUE_FILE = Path.home() / ".config" / "site-ops" / "revenue.json"


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _list_archive_dates(repo_dir: Path) -> list[str]:
    arch = repo_dir / "reports" / "archive"
    if not arch.is_dir():
        return []
    out: list[str] = []
    for child in arch.iterdir():
        if child.is_dir() and DATE_DIR_RE.match(child.name):
            try:
                date.fromisoformat(child.name)
                out.append(child.name)
            except ValueError:
                continue
    return sorted(out)


def _pct_delta(curr: float | None, prev: float | None) -> float | None:
    if curr is None or prev is None or prev <= 0:
        return None
    return round((curr - prev) / prev * 100.0, 1)


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_gsc(latest_dir: Path, prev_dir: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    """Return (gsc_metrics_or_None, error_message_or_None)."""
    data = _read_json_safe(latest_dir / "gsc.json")
    if not data:
        return None, None
    if data.get("error"):
        return None, str(data["error"]).strip()
    totals = data.get("totals") or {}
    clicks = _num(totals.get("clicks"))
    impressions = _num(totals.get("impressions"))
    ctr = _num(totals.get("ctr"))
    position = _num(totals.get("position"))
    if clicks is None and impressions is None:
        return None, None
    prev_clicks = prev_impr = None
    if prev_dir is not None:
        pdata = _read_json_safe(prev_dir / "gsc.json")
        if pdata and not pdata.get("error"):
            pt = pdata.get("totals") or {}
            prev_clicks = _num(pt.get("clicks"))
            prev_impr = _num(pt.get("impressions"))
    dr = data.get("date_range") or {}
    return {
        "clicks": int(round(clicks)) if clicks is not None else 0,
        "impressions": int(round(impressions)) if impressions is not None else 0,
        "ctr_pct": round(ctr, 2) if ctr is not None else None,
        "position": round(position, 1) if position is not None else None,
        "clicks_prev": int(round(prev_clicks)) if prev_clicks is not None else None,
        "clicks_delta_pct": _pct_delta(clicks, prev_clicks),
        "impressions_delta_pct": _pct_delta(impressions, prev_impr),
        "date_start": str(dr.get("start") or ""),
        "date_end": str(dr.get("end") or ""),
    }, None


def _parse_gsc_ai(latest_dir: Path, gsc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Parse archived gsc-ai.json (scope='generativeAi', web + webMultimodal)."""
    data = _read_json_safe(latest_dir / "gsc-ai.json")
    if not data or data.get("error"):
        return None
    web = data.get("web") if isinstance(data.get("web"), dict) else None
    mm = data.get("web_multimodal") if isinstance(data.get("web_multimodal"), dict) else None
    if web is None and mm is None:
        return None

    web_clicks = int(round(_num(web.get("clicks")) or 0)) if web else 0
    web_impr = int(round(_num(web.get("impressions")) or 0)) if web else 0
    web_prev_clicks = int(round(_num(web.get("prev_clicks")))) if (web and _num(web.get("prev_clicks")) is not None) else None
    web_ctr = _num(web.get("ctr")) if web else None
    web_delta = _num(web.get("clicks_delta_pct")) if web else None
    share_c = _num(web.get("share_of_overall_clicks_pct")) if web else None
    share_i = _num(web.get("share_of_overall_impressions_pct")) if web else None
    if share_c is None and gsc and gsc.get("clicks", 0) > 0:
        share_c = round(web_clicks / gsc["clicks"] * 100.0, 2)
    if share_i is None and gsc and gsc.get("impressions", 0) > 0:
        share_i = round(web_impr / gsc["impressions"] * 100.0, 2)

    mm_clicks = int(round(_num(mm.get("clicks")) or 0)) if mm else 0
    mm_impr = int(round(_num(mm.get("impressions")) or 0)) if mm else 0
    mm_delta = _num(mm.get("clicks_delta_pct")) if mm else None

    top_pages = []
    if web and isinstance(web.get("top_pages"), list):
        for p in web["top_pages"][:5]:
            if isinstance(p, dict) and p.get("page"):
                top_pages.append({
                    "page": str(p["page"]),
                    "clicks": int(round(_num(p.get("clicks")) or 0)),
                    "impressions": int(round(_num(p.get("impressions")) or 0)),
                })

    return {
        "web_clicks": web_clicks,
        "web_impressions": web_impr,
        "web_ctr_pct": round(web_ctr, 2) if web_ctr is not None else None,
        "web_clicks_prev": web_prev_clicks,
        "web_clicks_delta_pct": round(web_delta, 1) if web_delta is not None else None,
        "share_clicks_pct": round(share_c, 2) if share_c is not None else None,
        "share_impressions_pct": round(share_i, 2) if share_i is not None else None,
        "mm_clicks": mm_clicks,
        "mm_impressions": mm_impr,
        "mm_clicks_delta_pct": round(mm_delta, 1) if mm_delta is not None else None,
        "has_multimodal": mm is not None,
        "top_pages": top_pages,
    }


def _parse_ga4(latest_dir: Path, goal_event: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (normalized_ga4_summary, raw_ga4_ops_dict_or_None)."""
    ops = _read_json_safe(latest_dir / "ga4-ops.json")
    if ops and isinstance(ops.get("overview"), dict):
        summary = (ops.get("overview") or {}).get("summary") or {}
        sess = summary.get("sessions") or {}
        eng = summary.get("engagementRate_pct") or {}
        ai_sum = (ops.get("ai_referrals") or {}).get("summary") or {}

        funnel_steps = (ops.get("funnel") or {}).get("steps") or []
        goal_step = None
        if funnel_steps:
            if goal_event:
                goal_step = next((s for s in funnel_steps if isinstance(s, dict) and s.get("event") == goal_event), None)
            if goal_step is None and isinstance(funnel_steps[-1], dict):
                goal_step = funnel_steps[-1]

        promo_steps = (ops.get("promo_funnel") or {}).get("steps") or []
        promo_ctr = None
        promo_clicks = None
        promo_impr = None
        if len(promo_steps) >= 2 and isinstance(promo_steps[0], dict) and isinstance(promo_steps[-1], dict):
            promo_impr = int(round(_num(promo_steps[0].get("users")) or 0))
            promo_clicks = int(round(_num(promo_steps[-1].get("users")) or 0))
            promo_ctr = _num(promo_steps[-1].get("step_conv_pct"))

        curr_s = _num(sess.get("current"))
        prev_s = _num(sess.get("previous"))
        win = (ops.get("overview") or {}).get("window") or {}
        parsed = {
            "source": "ga4_ops",
            "sessions": int(round(curr_s)) if curr_s is not None else 0,
            "sessions_prev": int(round(prev_s)) if prev_s is not None else None,
            "sessions_delta_pct": _num(sess.get("delta_pct")),
            "engagement_rate_pct": _num(eng.get("current")),
            "engagement_delta_pp": _num(eng.get("delta_pp")),
            "ai_sessions": int(round(_num(ai_sum.get("ai_sessions")) or 0)),
            "ai_share_pct": _num(ai_sum.get("ai_share_of_total_pct")),
            "goal_event": str(goal_step.get("event") or "") if goal_step else "",
            "goal_users": int(round(_num(goal_step.get("users")) or 0)) if goal_step else None,
            "goal_conv_pct": _num(goal_step.get("cum_conv_pct")) if goal_step else None,
            "funnel_steps": [
                {
                    "event": str(s.get("event") or ""),
                    "users": int(round(_num(s.get("users")) or 0)),
                    "step_conv_pct": _num(s.get("step_conv_pct")),
                    "cum_conv_pct": _num(s.get("cum_conv_pct")),
                }
                for s in funnel_steps
                if isinstance(s, dict)
            ],
            "promo_impressions": promo_impr,
            "promo_clicks": promo_clicks,
            "promo_ctr_pct": round(promo_ctr, 2) if promo_ctr is not None else None,
            "date_start": str(win.get("start") or ""),
            "date_end": str(win.get("end") or ""),
        }
        return parsed, ops

    legacy = _read_json_safe(latest_dir / "ga4.json")
    if legacy and not legacy.get("error"):
        totals = legacy.get("totals") or {}
        sessions = _num(totals.get("sessions"))
        if sessions is None:
            return None, None
        dr = legacy.get("date_range") or {}
        return {
            "source": "ga4_organic",
            "sessions": int(round(sessions)),
            "sessions_prev": None,
            "sessions_delta_pct": None,
            "engagement_rate_pct": None,
            "engagement_delta_pp": None,
            "ai_sessions": None,
            "ai_share_pct": None,
            "goal_event": "",
            "goal_users": None,
            "goal_conv_pct": None,
            "funnel_steps": [],
            "promo_impressions": None,
            "promo_clicks": None,
            "promo_ctr_pct": None,
            "date_start": str(dr.get("start") or ""),
            "date_end": str(dr.get("end") or ""),
        }, None

    return None, None


def _parse_inspection(latest_dir: Path) -> dict[str, int] | None:
    data = _read_json_safe(latest_dir / "inspection.json")
    if not data or data.get("error"):
        return None
    s = data.get("summary") or {}
    if not isinstance(s, dict):
        return None
    passed = int(_num(s.get("pass")) or 0)
    failed = int(_num(s.get("fail")) or 0)
    neutral = int(_num(s.get("neutral")) or 0)
    err = int(_num(s.get("error")) or 0)
    total = int(_num(data.get("total")) or (passed + failed + neutral + err))
    if total == 0:
        return None
    return {"pass": passed, "fail": failed, "neutral": neutral, "error": err, "total": total}


def load_backlink_stats(db_path: Path | None, today: date) -> dict[str, dict[str, int]] | None:
    """Read integer submission counts per project domain strictly in read-only mode."""
    if db_path is None or not db_path.is_file():
        return None
    cutoff = (today - timedelta(days=7)).isoformat()
    con = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "projects" not in tables:
            return {}
        out: dict[str, dict[str, int]] = {}
        proj_rows = cur.execute("SELECT id, domain FROM projects").fetchall()
        id_to_dom: dict[int, str] = {}
        for pid, dom in proj_rows:
            if dom:
                norm = normalize_domain(str(dom))
                id_to_dom[int(pid)] = norm
                out[norm] = {"live": 0, "pending": 0, "manual": 0, "failed": 0, "total": 0, "recent_7d": 0}
        if "submissions" not in tables:
            return out
        for pid, status, submitted_at, created_at in cur.execute(
            "SELECT project_id, status, submitted_at, created_at FROM submissions"
        ).fetchall():
            dom = id_to_dom.get(int(pid)) if pid is not None else None
            if not dom:
                continue
            bucket = out[dom]
            bucket["total"] += 1
            st = str(status or "").strip().lower()
            if st == "live":
                bucket["live"] += 1
            elif st in {"pending_moderation", "pending"}:
                bucket["pending"] += 1
            elif st == "needs_manual":
                bucket["manual"] += 1
            elif st == "failed":
                bucket["failed"] += 1
            ts = str(submitted_at or created_at or "")[:10]
            if ts >= cutoff:
                bucket["recent_7d"] += 1
        return out
    finally:
        con.close()


def load_revenue_ledger(path: Path | None) -> dict[str, Any] | None:
    """Read optional manual revenue.json (latest period + previous period for delta)."""
    if path is None or not path.is_file():
        return None
    data = _read_json_safe(path)
    if not data:
        return None
    periods = data.get("periods")
    if not isinstance(periods, dict) or not periods:
        return None
    currency = str(data.get("currency") or "USD").strip().upper()
    keys = sorted(str(k) for k in periods.keys() if isinstance(periods[k], dict))
    if not keys:
        return None
    latest_key = keys[-1]
    prev_key = keys[-2] if len(keys) >= 2 else None

    def _norm_period(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
        res: dict[str, dict[str, Any]] = {}
        for dom, val in raw.items():
            norm = normalize_domain(str(dom))
            if not norm:
                continue
            if isinstance(val, (int, float)):
                res[norm] = {"ads": 0.0, "saas": 0.0, "total": round(float(val), 2), "note": ""}
            elif isinstance(val, dict):
                ads = round(_num(val.get("ads")) or 0.0, 2)
                saas = round(_num(val.get("saas")) or 0.0, 2)
                explicit = _num(val.get("total"))
                total = round(explicit if explicit is not None else ads + saas, 2)
                res[norm] = {"ads": ads, "saas": saas, "total": total, "note": str(val.get("note") or "").strip()}
        return res

    latest_map = _norm_period(periods[latest_key])
    prev_map = _norm_period(periods[prev_key]) if prev_key else {}
    return {
        "path": str(path),
        "currency": currency,
        "period": latest_key,
        "prev_period": prev_key,
        "latest": latest_map,
        "previous": prev_map,
    }


def _fetch_google_status(skip_network: bool, timeout: int = 5) -> dict[str, Any]:
    if skip_network:
        return {
            "verdict": "SKIPPED",
            "freeze": False,
            "summary": "离线模式（--no-network），未拉取 Google Search Status Dashboard。",
            "url": "https://status.search.google.com/",
        }
    try:
        incidents = fetch_incidents(timeout=timeout)
        res = evaluate_window(incidents)
        return {
            "verdict": res["verdict"],
            "freeze": bool(res["freeze"]),
            "summary": res["summary"],
            "checked_at_utc": res.get("checked_at_utc", ""),
            "url": "https://status.search.google.com/",
        }
    except Exception as exc:
        return {
            "verdict": "UNAVAILABLE",
            "freeze": False,
            "summary": f"暂时无法获取 Google 算法状态（{str(exc)[:100]}）。",
            "url": "https://status.search.google.com/",
        }


def build_portfolio_data(
    registry_path: Path,
    *,
    claude_seo_path: Path | None = None,
    backlinks_db_path: Path | None = None,
    repos_dir: Path | None = None,
    seo_project_config_path: Path | None = None,
    revenue_path: Path | None = None,
    stale_days: int = 10,
    upcoming_days: int = 14,
    no_network: bool = False,
    status_timeout: int = 5,
    today: date | None = None,
) -> dict[str, Any]:
    ref_today = today or date.today()
    reg_audit = audit_registry(
        registry_path,
        claude_seo_path=claude_seo_path,
        backlinks_db_path=backlinks_db_path,
        repos_dir=repos_dir,
        seo_project_config_path=seo_project_config_path,
        stale_days=stale_days,
        today=ref_today,
    )
    _, raw_sites = load_raw_registry(registry_path)
    raw_by_dom = {normalize_domain(str(k)): (v if isinstance(v, dict) else {}) for k, v in raw_sites.items() if not str(k).startswith("_")}

    bl_stats = load_backlink_stats(backlinks_db_path, ref_today)
    revenue = load_revenue_ledger(revenue_path)
    google_status = _fetch_google_status(skip_network=no_network, timeout=status_timeout)

    findings_by_site: dict[str, list[dict[str, str]]] = {}
    global_findings: list[dict[str, str]] = []
    for f in reg_audit["findings"]:
        if f["severity"] == "INFO":
            continue
        site_key = f["site"]
        if site_key == "*" or "," in site_key:
            global_findings.append(f)
        else:
            findings_by_site.setdefault(site_key, []).append(f)

    checkpoints: list[dict[str, Any]] = []
    sites_out: list[dict[str, Any]] = []

    tot_gsc_clicks = 0
    tot_gsc_curr_matched = 0
    tot_gsc_prev_matched = 0
    tot_gsc_ai_clicks = 0
    tot_gsc_ai_impr = 0
    tot_gsc_ai_curr_matched = 0
    tot_gsc_ai_prev_matched = 0
    tot_gsc_ai_overall_denom = 0
    tot_gsc_ai_mm_clicks = 0
    tot_gsc_ai_mm_impr = 0
    tot_ga4_sessions = 0
    tot_ga4_curr_matched = 0
    tot_ga4_prev_matched = 0
    tot_due = 0
    tot_upcoming = 0
    tot_bl_live = 0
    tot_bl_pending = 0
    tot_bl_recent = 0

    for row in reg_audit["sites"]:
        domain = row["domain"]
        raw_meta = raw_by_dom.get(domain, {})
        goal_event = str(raw_meta.get("goal_event") or "").strip()
        repo_path = Path(row["repo"]) if row["repo"] else None
        repo_exists = bool(row["repo_exists"] and repo_path is not None)

        gsc = None
        gsc_error = None
        gsc_ai = None
        ga4 = None
        ga4_ops_raw = None
        inspection = None
        prev_arch = None
        latest_arch = row["latest_archive"]

        if repo_exists and repo_path is not None:
            dates = _list_archive_dates(repo_path)
            if dates:
                latest_arch = dates[-1]
                prev_arch = dates[-2] if len(dates) >= 2 else None
                latest_dir = repo_path / "reports" / "archive" / latest_arch
                prev_dir = repo_path / "reports" / "archive" / prev_arch if prev_arch else None
                gsc, gsc_error = _parse_gsc(latest_dir, prev_dir)
                gsc_ai = _parse_gsc_ai(latest_dir, gsc)
                ga4, ga4_ops_raw = _parse_ga4(latest_dir, goal_event)
                inspection = _parse_inspection(latest_dir)

            rem_scan = scan_repo_ops_logs(repo_path, today=ref_today, upcoming_days=upcoming_days)
            for item in rem_scan["due"]:
                log_abs = (repo_path / item["source"]).resolve()
                checkpoints.append({
                    "domain": domain,
                    "bucket": "due",
                    "review_date": item["review_date"],
                    "overdue_days": item["overdue_days"],
                    "days_until": item["days_until"],
                    "summary": item["summary"],
                    "source": item["source"],
                    "line": item["line"],
                    "file_uri": log_abs.as_uri(),
                })
            for item in rem_scan["upcoming"]:
                log_abs = (repo_path / item["source"]).resolve()
                checkpoints.append({
                    "domain": domain,
                    "bucket": "upcoming",
                    "review_date": item["review_date"],
                    "overdue_days": 0,
                    "days_until": item["days_until"],
                    "summary": item["summary"],
                    "source": item["source"],
                    "line": item["line"],
                    "file_uri": log_abs.as_uri(),
                })
            due_cnt = len(rem_scan["due"])
            up_cnt = len(rem_scan["upcoming"])
        else:
            rem_scan = None
            due_cnt = 0
            up_cnt = 0

        anomalies = detect_ops_anomalies(ga4_ops_raw, rem_scan) if row["status"] == "active" else []
        site_findings = list(findings_by_site.get(domain, []))
        if gsc_error and row["status"] == "active":
            short_err = gsc_error if len(gsc_error) <= 140 else gsc_error[:139] + "…"
            site_findings.append({"severity": "YELLOW", "code": "gsc_archive_error", "site": domain, "message": f"GSC 归档拉取失败：{short_err}"})
        p0_cnt = sum(1 for a in anomalies if a["severity"] == "P0") + sum(1 for f in site_findings if f["severity"] == "RED")
        p1_cnt = sum(1 for a in anomalies if a["severity"] == "P1") + sum(1 for f in site_findings if f["severity"] == "YELLOW")

        age_days = (ref_today - date.fromisoformat(latest_arch)).days if latest_arch else None
        is_stale = bool(age_days is not None and age_days > stale_days and row["status"] == "active")

        bl = bl_stats.get(domain) if bl_stats is not None else None
        rev_curr = revenue["latest"].get(domain) if revenue else None
        rev_prev = revenue["previous"].get(domain) if revenue else None

        if row["status"] == "active":
            if gsc:
                tot_gsc_clicks += gsc["clicks"]
                if gsc["clicks_prev"] is not None:
                    tot_gsc_curr_matched += gsc["clicks"]
                    tot_gsc_prev_matched += gsc["clicks_prev"]
            if gsc_ai:
                tot_gsc_ai_clicks += gsc_ai["web_clicks"]
                tot_gsc_ai_impr += gsc_ai["web_impressions"]
                tot_gsc_ai_mm_clicks += gsc_ai["mm_clicks"]
                tot_gsc_ai_mm_impr += gsc_ai["mm_impressions"]
                if gsc_ai["web_clicks_prev"] is not None:
                    tot_gsc_ai_curr_matched += gsc_ai["web_clicks"]
                    tot_gsc_ai_prev_matched += gsc_ai["web_clicks_prev"]
                if gsc and gsc["clicks"] > 0:
                    tot_gsc_ai_overall_denom += gsc["clicks"]
            if ga4:
                tot_ga4_sessions += ga4["sessions"]
                if ga4["sessions_prev"] is not None:
                    tot_ga4_curr_matched += ga4["sessions"]
                    tot_ga4_prev_matched += ga4["sessions_prev"]
            tot_due += due_cnt
            tot_upcoming += up_cnt
        if bl:
            tot_bl_live += bl["live"]
            tot_bl_pending += bl["pending"]
            tot_bl_recent += bl["recent_7d"]

        sites_out.append({
            "domain": domain,
            "status": row["status"],
            "archetype": row["archetype"],
            "monetization": row["monetization"],
            "stack": row["stack"],
            "repo": row["repo"],
            "repo_exists": repo_exists,
            "ga4_property_id": row["ga4_property_id"],
            "wf_present": len(row["present_workflows"]),
            "wf_expected": len(row["expected_workflows"]),
            "wf_missing": row["missing_workflows"],
            "latest_archive": latest_arch,
            "prev_archive": prev_arch,
            "archive_age_days": age_days,
            "is_stale": is_stale,
            "gsc": gsc,
            "gsc_error": gsc_error,
            "gsc_ai": gsc_ai,
            "ga4": ga4,
            "inspection": inspection,
            "backlinks": bl,
            "revenue": rev_curr,
            "revenue_prev": rev_prev,
            "due_count": due_cnt,
            "upcoming_count": up_cnt,
            "anomalies": anomalies,
            "registry_findings": site_findings,
            "p0_count": p0_cnt,
            "p1_count": p1_cnt,
        })

    # Add drift findings for unregistered domains/repos not attached to a registered site row
    attached = {s["domain"] for s in sites_out}
    for k, items in findings_by_site.items():
        if k not in attached:
            global_findings.extend(items)

    sites_out.sort(
        key=lambda s: (
            0 if s["status"] == "active" else 1,
            -(s["gsc"]["clicks"] if s["gsc"] else -1),
            -(s["ga4"]["sessions"] if s["ga4"] else -1),
            s["domain"],
        )
    )
    checkpoints.sort(key=lambda c: (0 if c["bucket"] == "due" else 1, c["review_date"], c["domain"], c["line"]))

    rev_summary = None
    if revenue:
        curr_total = round(sum(v["total"] for v in revenue["latest"].values()), 2)
        prev_total = round(sum(v["total"] for v in revenue["previous"].values()), 2) if revenue["prev_period"] else None
        rev_summary = {
            "currency": revenue["currency"],
            "period": revenue["period"],
            "prev_period": revenue["prev_period"],
            "total": curr_total,
            "prev_total": prev_total,
            "delta_pct": _pct_delta(curr_total, prev_total),
        }

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "as_of": ref_today.isoformat(),
        "stale_days": stale_days,
        "upcoming_days": upcoming_days,
        "registry_path": str(registry_path),
        "google_status": google_status,
        "has_gsc_ai": any(s["gsc_ai"] is not None for s in sites_out),
        "has_backlinks_db": bl_stats is not None,
        "has_revenue": rev_summary is not None,
        "revenue_summary": rev_summary,
        "totals": {
            "active_sites": sum(1 for s in sites_out if s["status"] == "active"),
            "inactive_sites": sum(1 for s in sites_out if s["status"] != "active"),
            "ignored_domains": reg_audit["summary"].get("ignored_domains", 0),
            "gsc_clicks": tot_gsc_clicks,
            "gsc_clicks_delta_pct": _pct_delta(tot_gsc_curr_matched, tot_gsc_prev_matched) if tot_gsc_prev_matched > 0 else None,
            "gsc_ai_clicks": tot_gsc_ai_clicks,
            "gsc_ai_impressions": tot_gsc_ai_impr,
            "gsc_ai_clicks_delta_pct": _pct_delta(tot_gsc_ai_curr_matched, tot_gsc_ai_prev_matched) if tot_gsc_ai_prev_matched > 0 else None,
            "gsc_ai_share_pct": round(tot_gsc_ai_clicks / tot_gsc_ai_overall_denom * 100.0, 1) if tot_gsc_ai_overall_denom > 0 else None,
            "gsc_ai_mm_clicks": tot_gsc_ai_mm_clicks,
            "gsc_ai_mm_impressions": tot_gsc_ai_mm_impr,
            "ga4_sessions": tot_ga4_sessions,
            "ga4_sessions_delta_pct": _pct_delta(tot_ga4_curr_matched, tot_ga4_prev_matched) if tot_ga4_prev_matched > 0 else None,
            "due_checkpoints": tot_due,
            "upcoming_checkpoints": tot_upcoming,
            "backlinks_live": tot_bl_live,
            "backlinks_pending": tot_bl_pending,
            "backlinks_recent_7d": tot_bl_recent,
            "p0_total": sum(s["p0_count"] for s in sites_out),
            "p1_total": sum(s["p1_count"] for s in sites_out),
        },
        "sites": sites_out,
        "checkpoints": checkpoints,
        "global_findings": global_findings,
    }


def _fmt_int(val: int | None) -> str:
    return "—" if val is None else f"{val:,}"


def _fmt_delta_text(val: float | None, suffix: str = "%") -> str:
    if val is None:
        return ""
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.1f}{suffix}"


def _fmt_money(val: float | None, currency: str = "USD") -> str:
    if val is None:
        return "—"
    sym = {"USD": "$", "CNY": "¥", "EUR": "€", "GBP": "£"}.get(currency, f"{currency} ")
    return f"{sym}{val:,.2f}"


def _delta_span(val: float | None, suffix: str = "%", invert: bool = False) -> str:
    if val is None:
        return ""
    good = val < 0 if invert else val > 0
    bad = val > 0 if invert else val < 0
    cls = "delta-up" if good else ("delta-down" if bad else "delta-flat")
    return f'<span class="delta {cls}">{_esc(_fmt_delta_text(val, suffix))}</span>'


def _svg_icon(name: str) -> str:
    paths = {
        "check": '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5.5"/>',
        "alert": '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
        "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
        "info": '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
        "ext": '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
        "chev": '<path d="m9 6 6 6-6 6"/>',
    }
    return (
        '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f"{paths.get(name, '')}</svg>"
    )


def format_markdown(data: dict[str, Any]) -> str:
    t = data["totals"]
    gs = data["google_status"]
    lines = [
        f"# 站群总览 ({data['as_of']})",
        "",
        f"- **Google 算法窗口**：`{gs['verdict']}` — {gs['summary']}",
        f"- **活跃站点**：`{t['active_sites']}` | **GSC 周点击**：`{_fmt_int(t['gsc_clicks'])}` {_fmt_delta_text(t['gsc_clicks_delta_pct'])} | **GA4 周会话**：`{_fmt_int(t['ga4_sessions'])}` {_fmt_delta_text(t['ga4_sessions_delta_pct'])} | **待复盘**：逾期 `{t['due_checkpoints']}` / 近 {data['upcoming_days']} 天 `{t['upcoming_checkpoints']}`",
    ]
    if data.get("has_gsc_ai"):
        ai_share = f"（占总盘 {t['gsc_ai_share_pct']:.1f}%）" if t.get("gsc_ai_share_pct") is not None else ""
        mm_part = f" · 多模态 `{_fmt_int(t['gsc_ai_mm_clicks'])}`"
        lines.append(
            f"- **GSC AI 搜索（已含在总盘）**：Web AI `{_fmt_int(t['gsc_ai_clicks'])}` {_fmt_delta_text(t.get('gsc_ai_clicks_delta_pct'))}{ai_share}{mm_part}"
        )
    if data["has_backlinks_db"]:
        lines.append(f"- **外链汇总**：已上墙 `{t['backlinks_live']}` / 待审核 `{t['backlinks_pending']}` / 近 7 天 `+{t['backlinks_recent_7d']}`")
    if data["revenue_summary"]:
        rs = data["revenue_summary"]
        lines.append(f"- **收入（{rs['period']}）**：`{_fmt_money(rs['total'], rs['currency'])}` {_fmt_delta_text(rs['delta_pct'])}")
    show_ai_md = bool(data.get("has_gsc_ai"))
    if show_ai_md:
        lines.extend(["", "| 站点 | 归档 | GSC 点击 | GSC AI (Web / 多模态) | GA4 会话 | 核心漏斗 | 索引 | Workflow | 告警 |", "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |"])
    else:
        lines.extend(["", "| 站点 | 归档 | GSC 点击 | GA4 会话 | 核心漏斗 | 索引 | Workflow | 告警 |", "| --- | --- | ---: | ---: | ---: | --- | --- | --- |"])
    for s in data["sites"]:
        arch = f"{s['latest_archive']} ({s['archive_age_days']}d)" if s["latest_archive"] else "—"
        gsc_c = f"{_fmt_int(s['gsc']['clicks'])} {_fmt_delta_text(s['gsc']['clicks_delta_pct'])}".strip() if s["gsc"] else "—"
        ga4_c = f"{_fmt_int(s['ga4']['sessions'])} {_fmt_delta_text(s['ga4']['sessions_delta_pct'])}".strip() if s["ga4"] else "—"
        fn_c = f"{s['ga4']['goal_conv_pct']:.1f}%" if (s["ga4"] and s["ga4"]["goal_conv_pct"] is not None) else "—"
        ins_c = f"{s['inspection']['pass']}/{s['inspection']['total']}" if s["inspection"] else "—"
        wf_c = f"{s['wf_present']}/{s['wf_expected']}" if s["wf_expected"] else "—"
        al_c = f"P0:{s['p0_count']} P1:{s['p1_count']}" if (s["p0_count"] or s["p1_count"]) else "正常"
        if show_ai_md:
            ai = s.get("gsc_ai")
            if ai:
                sh = f" ({ai['share_clicks_pct']:.1f}%)" if ai.get("share_clicks_pct") is not None else ""
                mm_s = f" / MM:{_fmt_int(ai['mm_clicks'])}" if ai.get("has_multimodal") else ""
                ai_c = f"{_fmt_int(ai['web_clicks'])}{sh}{mm_s}"
            else:
                ai_c = "—"
            lines.append(f"| `{s['domain']}` | {arch} | {gsc_c} | {ai_c} | {ga4_c} | {fn_c} | {ins_c} | {wf_c} | {al_c} |")
        else:
            lines.append(f"| `{s['domain']}` | {arch} | {gsc_c} | {ga4_c} | {fn_c} | {ins_c} | {wf_c} | {al_c} |")
    if data["checkpoints"]:
        lines.extend(["", f"## 待复盘与待跟进（共 {len(data['checkpoints'])} 项）", ""])
        for c in data["checkpoints"]:
            tag = f"逾期{c['overdue_days']}天" if c["overdue_days"] > 0 else ("今日" if c["days_until"] == 0 else f"{c['days_until']}天后")
            lines.append(f"- **{c['review_date']}**（{tag}）`{c['domain']}` — {c['summary']}")
    return "\n".join(lines)


def render_html(data: dict[str, Any], refresh_cmd: str) -> str:
    t = data["totals"]
    gs = data["google_status"]
    rs = data["revenue_summary"]
    currency = rs["currency"] if rs else "USD"
    show_ai = bool(data.get("has_gsc_ai"))
    show_bl = data["has_backlinks_db"]
    show_rev = data["has_revenue"]

    verdict = str(gs.get("verdict") or "UNAVAILABLE")
    if gs.get("freeze"):
        gs_cls, gs_ic, gs_label = "banner-danger", "shield", "建议冻结高风险改动"
    elif verdict.startswith("CAUTION"):
        gs_cls, gs_ic, gs_label = "banner-warn", "alert", "注意窗口（未冻结）"
    elif verdict == "CLEAR":
        gs_cls, gs_ic, gs_label = "banner-ok", "check", "窗口安全"
    else:
        gs_cls, gs_ic, gs_label = "banner-neutral", "info", "状态未拉取"

    # Build totals strip items
    ledger_items = [
        ("活跃站点", str(t["active_sites"]), f"非活跃 {t['inactive_sites']} · 已忽略 {t['ignored_domains']}"),
        ("GSC 周点击", _fmt_int(t["gsc_clicks"]), _delta_span(t["gsc_clicks_delta_pct"]) or '<span class="sub">较上周归档</span>'),
    ]
    if show_ai:
        ai_sub_parts = []
        if t.get("gsc_ai_clicks_delta_pct") is not None:
            ai_sub_parts.append(_delta_span(t["gsc_ai_clicks_delta_pct"]))
        if t.get("gsc_ai_share_pct") is not None:
            ai_sub_parts.append(f'<span class="sub">占总盘 {t["gsc_ai_share_pct"]:.1f}%</span>')
        ai_sub_parts.append(f'<span class="sub">多模态 {_fmt_int(t.get("gsc_ai_mm_clicks", 0))}</span>')
        ledger_items.append(("GSC AI 点击", _fmt_int(t["gsc_ai_clicks"]), " · ".join(ai_sub_parts)))
    ledger_items.extend([
        ("GA4 周会话", _fmt_int(t["ga4_sessions"]), _delta_span(t["ga4_sessions_delta_pct"]) or '<span class="sub">近 7 天汇总</span>'),
        (
            "待复盘 / 逾期",
            f"{t['upcoming_checkpoints'] + t['due_checkpoints']}",
            (f'<span class="delta delta-down">逾期 {t["due_checkpoints"]}</span>' if t["due_checkpoints"] else '<span class="delta delta-up">0 逾期</span>')
            + f' <span class="sub">· 近 {data["upcoming_days"]} 天</span>',
        ),
    ])
    if show_bl:
        ledger_items.append((
            "外链已上墙",
            _fmt_int(t["backlinks_live"]),
            f'<span class="sub">待审 {_fmt_int(t["backlinks_pending"])} · 7d +{_fmt_int(t["backlinks_recent_7d"])}</span>',
        ))
    if show_rev and rs:
        ledger_items.append((
            f"收入 ({rs['period']})",
            _fmt_money(rs["total"], currency),
            _delta_span(rs["delta_pct"]) or '<span class="sub">手动台账</span>',
        ))
    ledger_html = "".join(
        f'<div class="ledger-cell"><div class="ledger-label">{_esc(lbl)}</div>'
        f'<div class="ledger-val">{_esc(val)}</div><div class="ledger-sub">{sub}</div></div>'
        for lbl, val, sub in ledger_items
    )

    # Build site rows
    site_rows_html: list[str] = []
    colspan = 7 + (1 if show_ai else 0) + (1 if show_bl else 0) + (1 if show_rev else 0)
    for idx, s in enumerate(data["sites"]):
        mon = s["monetization"]
        mon_label = {"ads": "广告", "saas": "SaaS", "hybrid": "混合"}.get(mon, mon or "—")
        has_issue = "1" if (s["p0_count"] or s["p1_count"] or s["is_stale"] or s["wf_missing"]) else "0"
        row_cls = "site-row is-inactive" if s["status"] != "active" else "site-row"

        wf_ok = s["wf_expected"] == 0 or s["wf_present"] == s["wf_expected"]
        wf_badge = (
            ""
            if s["wf_expected"] == 0
            else f'<span class="tag {"tag-ok" if wf_ok else "tag-warn"}" title="预期 workflow">WF {s["wf_present"]}/{s["wf_expected"]}</span>'
        )
        status_badge = "" if s["status"] == "active" else f'<span class="tag tag-neutral">{_esc(s["status"])}</span>'

        if s["latest_archive"]:
            age_cls = "tag-warn" if s["is_stale"] else "tag-neutral"
            arch_html = f'<div class="mono">{_esc(s["latest_archive"])}</div><div class="sub"><span class="tag {age_cls}">{s["archive_age_days"]}d</span></div>'
        else:
            arch_html = '<span class="sub">无归档</span>'

        if s["gsc"]:
            g = s["gsc"]
            pos_str = f"均位 {g['position']}" if g["position"] is not None else ""
            gsc_html = (
                f'<div class="num-main">{_fmt_int(g["clicks"])} {_delta_span(g["clicks_delta_pct"])}</div>'
                f'<div class="sub">曝光 {_fmt_int(g["impressions"])}{" · " + pos_str if pos_str else ""}</div>'
            )
        elif s.get("gsc_error"):
            gsc_html = '<div><span class="tag tag-warn">拉取失败</span></div><div class="sub">见状态明细</div>'
        else:
            gsc_html = '<span class="sub">—</span>'

        if s["ga4"]:
            ga = s["ga4"]
            sub_parts: list[str] = []
            if ga["source"] == "ga4_organic":
                sub_parts.append("仅自然流量")
            else:
                if ga["engagement_rate_pct"] is not None:
                    sub_parts.append(f"互动 {ga['engagement_rate_pct']:.1f}%")
                if ga["ai_sessions"] is not None:
                    sub_parts.append(f"AI {ga['ai_sessions']}")
            ga4_html = (
                f'<div class="num-main">{_fmt_int(ga["sessions"])} {_delta_span(ga["sessions_delta_pct"])}</div>'
                f'<div class="sub">{" · ".join(sub_parts) if sub_parts else "—"}</div>'
            )
        else:
            ga4_html = '<span class="sub">—</span>'

        if s["ga4"] and s["ga4"]["goal_conv_pct"] is not None:
            ga = s["ga4"]
            promo_txt = f"互推 {ga['promo_ctr_pct']:.2f}%" if ga["promo_ctr_pct"] is not None else f"{_fmt_int(ga['goal_users'])} 人"
            funnel_html = (
                f'<div class="num-main">{ga["goal_conv_pct"]:.1f}%</div>'
                f'<div class="sub mono-sm">{_esc(ga["goal_event"])} · {promo_txt}</div>'
            )
        else:
            funnel_html = '<span class="sub">—</span>'

        if s["inspection"]:
            ins = s["inspection"]
            ins_cls = "tag-ok" if (ins["fail"] == 0 and ins["neutral"] == 0 and ins["error"] == 0) else ("tag-danger" if ins["pass"] < ins["total"] / 2 else "tag-warn")
            extra_parts = []
            if ins["neutral"]:
                extra_parts.append(f"未编入 {ins['neutral']}")
            if ins["fail"]:
                extra_parts.append(f"失败 {ins['fail']}")
            if ins["error"]:
                extra_parts.append(f"报错 {ins['error']}")
            ins_html = (
                f'<div><span class="tag {ins_cls}">{ins["pass"]}/{ins["total"]}</span></div>'
                f'<div class="sub">{" · ".join(extra_parts) if extra_parts else "全部通过"}</div>'
            )
        else:
            ins_html = '<span class="sub">—</span>'

        extra_cols = ""
        if show_bl:
            bl = s["backlinks"]
            if bl:
                bl_html = (
                    f'<div class="num-main">{_fmt_int(bl["live"])}</div>'
                    f'<div class="sub">待审 {_fmt_int(bl["pending"])} · 7d +{_fmt_int(bl["recent_7d"])}</div>'
                )
            else:
                bl_html = '<span class="sub">—</span>'
            extra_cols += f'<td class="num">{bl_html}</td>'
        if show_rev:
            rv = s["revenue"]
            if rv:
                rv_sub = []
                if rv["ads"]:
                    rv_sub.append(f"广告 {_fmt_money(rv['ads'], currency)}")
                if rv["saas"]:
                    rv_sub.append(f"SaaS {_fmt_money(rv['saas'], currency)}")
                rv_html = (
                    f'<div class="num-main">{_fmt_money(rv["total"], currency)}</div>'
                    f'<div class="sub">{" · ".join(rv_sub) if rv_sub else _esc(rv.get("note") or "")}</div>'
                )
            else:
                rv_html = '<span class="sub">—</span>'
            extra_cols += f'<td class="num">{rv_html}</td>'

        ai_col = ""
        if show_ai:
            ai = s.get("gsc_ai")
            if ai:
                ai_sub = []
                if ai.get("share_clicks_pct") is not None:
                    ai_sub.append(f"占 {ai['share_clicks_pct']:.1f}%")
                if ai.get("has_multimodal"):
                    ai_sub.append(f"多模态 {_fmt_int(ai['mm_clicks'])}")
                ai_html = (
                    f'<div class="num-main">{_fmt_int(ai["web_clicks"])} {_delta_span(ai.get("web_clicks_delta_pct"))}</div>'
                    f'<div class="sub">{" · ".join(ai_sub) if ai_sub else "Web AI"}</div>'
                )
            else:
                ai_html = '<span class="sub">—</span>'
            ai_col = f'<td class="num">{ai_html}</td>'

        has_detail = bool(
            s["anomalies"]
            or s["registry_findings"]
            or (s["ga4"] and s["ga4"]["funnel_steps"])
            or (s.get("gsc_ai") and s["gsc_ai"].get("top_pages"))
        )
        pills: list[str] = []
        if s["p0_count"]:
            pills.append(f'<span class="tag tag-danger">P0 {s["p0_count"]}</span>')
        if s["p1_count"]:
            pills.append(f'<span class="tag tag-warn">P1 {s["p1_count"]}</span>')
        if not pills:
            pills.append('<span class="tag tag-ok">正常</span>')
        if has_detail:
            state_html = (
                f'<button type="button" class="detail-btn" data-toggle="det-{idx}" aria-expanded="false">'
                f'{"".join(pills)}{_svg_icon("chev")}</button>'
            )
        else:
            state_html = "".join(pills)

        site_rows_html.append(
            f'<tr class="{row_cls}" data-mon="{_esc(mon)}" data-issue="{has_issue}">'
            f'<td><div class="site-name"><a href="https://{_esc(s["domain"])}/" target="_blank" rel="noopener noreferrer">{_esc(s["domain"])}</a></div>'
            f'<div class="site-meta"><span class="tag tag-neutral">{_esc(mon_label)}</span>{wf_badge}{status_badge}</div></td>'
            f'<td>{arch_html}</td>'
            f'<td class="num">{gsc_html}</td>'
            f'{ai_col}'
            f'<td class="num">{ga4_html}</td>'
            f'<td class="num">{funnel_html}</td>'
            f'<td>{ins_html}</td>'
            f'{extra_cols}'
            f'<td>{state_html}</td>'
            f'</tr>'
        )

        if has_detail:
            det_blocks: list[str] = []
            if s.get("gsc_ai") and s["gsc_ai"].get("top_pages"):
                ai_pages_txt = " · ".join(
                    f'<code>{_esc("/" + "/".join(p["page"].split("/")[3:]) if "://" in p["page"] else p["page"])}</code> ({_fmt_int(p["clicks"])})'
                    for p in s["gsc_ai"]["top_pages"][:3]
                )
                mm_note = ""
                if s["gsc_ai"].get("has_multimodal"):
                    mm_note = f' · 多模态 {_fmt_int(s["gsc_ai"]["mm_clicks"])} 点击 / {_fmt_int(s["gsc_ai"]["mm_impressions"])} 曝光'
                det_blocks.append(f'<div class="det-line"><strong>GSC AI Top 页：</strong>{ai_pages_txt}{mm_note}</div>')
            if s["ga4"] and s["ga4"]["funnel_steps"]:
                steps_txt = " → ".join(
                    f'<code>{_esc(st["event"])}</code> {_fmt_int(st["users"])}'
                    + (f' ({st["step_conv_pct"]:.1f}%)' if i > 0 and st["step_conv_pct"] is not None else "")
                    for i, st in enumerate(s["ga4"]["funnel_steps"])
                )
                det_blocks.append(f'<div class="det-line"><strong>漏斗明细：</strong>{steps_txt}</div>')
            for a in s["anomalies"]:
                cls = "tag-danger" if a["severity"] == "P0" else "tag-warn"
                action_html = f' <span class="sub">— {_esc(a["action"])}</span>' if a.get("action") else ""
                det_blocks.append(
                    f'<div class="det-line"><span class="tag {cls}">{_esc(a["severity"])}</span> '
                    f'{_esc(a["message"])}{action_html}</div>'
                )
            for f in s["registry_findings"]:
                cls = "tag-danger" if f["severity"] == "RED" else "tag-warn"
                det_blocks.append(f'<div class="det-line"><span class="tag {cls}">{_esc(f["severity"])}</span> {_esc(f["message"])}</div>')
            site_rows_html.append(
                f'<tr class="detail-row" id="det-{idx}" hidden><td colspan="{colspan}">{"".join(det_blocks)}</td></tr>'
            )

    if not site_rows_html:
        site_rows_html.append(f'<tr><td colspan="{colspan}" class="empty">注册表中暂无站点，请检查 <code>{_esc(data["registry_path"])}</code>。</td></tr>')

    # Checkpoints list
    cp_html_parts: list[str] = []
    for c in data["checkpoints"]:
        if c["overdue_days"] > 0:
            badge = f'<span class="tag tag-danger">逾期 {c["overdue_days"]}d</span>'
        elif c["days_until"] == 0:
            badge = '<span class="tag tag-danger">今日到期</span>'
        elif c["days_until"] <= 3:
            badge = f'<span class="tag tag-warn">{c["days_until"]}d 后</span>'
        else:
            badge = f'<span class="tag tag-neutral">{c["days_until"]}d 后</span>'
        cp_html_parts.append(
            f'<li class="item-row"><div class="item-head">{badge}'
            f'<span class="mono-sm">{_esc(c["review_date"])}</span>'
            f'<span class="tag tag-neutral">{_esc(c["domain"])}</span>'
            f'<a class="item-src" href="{_esc(c["file_uri"])}">{_esc(c["source"])}:{c["line"]}</a></div>'
            f'<div class="item-body">{_esc(c["summary"])}</div></li>'
        )
    cp_html = (
        f'<ul class="item-list">{"".join(cp_html_parts)}</ul>'
        if cp_html_parts
        else f'<p class="empty">未来 {data["upcoming_days"]} 天内没有待复盘或待跟进项。</p>'
    )

    # Combined alerts panel
    alert_parts: list[str] = []
    for s in data["sites"]:
        for a in s["anomalies"]:
            cls = "tag-danger" if a["severity"] == "P0" else "tag-warn"
            alert_parts.append(
                f'<li class="item-row" data-sev="{_esc(a["severity"])}"><div class="item-head">'
                f'<span class="tag {cls}">{_esc(a["severity"])}</span>'
                f'<span class="tag tag-neutral">{_esc(s["domain"])}</span></div>'
                f'<div class="item-body">{_esc(a["message"])}</div></li>'
            )
        for f in s["registry_findings"]:
            cls = "tag-danger" if f["severity"] == "RED" else "tag-warn"
            alert_parts.append(
                f'<li class="item-row" data-sev="{_esc(f["severity"])}"><div class="item-head">'
                f'<span class="tag {cls}">{_esc(f["severity"])}</span>'
                f'<span class="tag tag-neutral">{_esc(s["domain"])}</span></div>'
                f'<div class="item-body">{_esc(f["message"])}</div></li>'
            )
    for f in data["global_findings"]:
        cls = "tag-danger" if f["severity"] == "RED" else "tag-warn"
        alert_parts.append(
            f'<li class="item-row"><div class="item-head">'
            f'<span class="tag {cls}">{_esc(f["severity"])}</span>'
            f'<span class="tag tag-neutral">{_esc(f["site"])}</span></div>'
            f'<div class="item-body">{_esc(f["message"])}</div></li>'
        )
    alerts_html = (
        f'<ul class="item-list">{"".join(alert_parts)}</ul>'
        if alert_parts
        else '<p class="empty">当前无 P0/P1 运营异常或配置缺失。</p>'
    )

    ai_header = '<th class="num" title="已含在 GSC 总盘内（含 Web AI 与 webMultimodal）">GSC AI (7d)</th>' if show_ai else ""
    extra_headers = ""
    if show_bl:
        extra_headers += '<th class="num">外链</th>'
    if show_rev:
        extra_headers += '<th class="num">收入</th>'

    rev_hint = "" if show_rev else ' · 如需展示收入列，可复制 <code>revenue.example.json</code> 到 <code>~/.config/site-ops/revenue.json</code>'

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>站群总览 · {_esc(data["as_of"])}</title>
<style>
:root {{
  --bg: #f5f5f1;
  --surface: #ffffff;
  --surface-soft: #fafaf7;
  --border: #e3e2da;
  --border-strong: #cbc9be;
  --ink: #18181b;
  --ink-muted: #52514a;
  --ink-faint: #6c6a61;
  --link: #1d4ed8;
  --link-hover: #1e3a8a;
  --ok-fg: #166534;
  --ok-bg: #ecfdf3;
  --ok-bd: #bbf7d0;
  --warn-fg: #92400e;
  --warn-bg: #fffbeb;
  --warn-bd: #fde68a;
  --bad-fg: #991b1b;
  --bad-bg: #fef2f2;
  --bad-bd: #fecaca;
  --radius: 12px;
  --sans: "PingFang SC", "Hiragino Sans GB", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
}}
* {{ box-sizing: border-box; }}
::selection {{ background: #dbeafe; color: #1e3a8a; }}
body {{
  margin: 0;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--ink);
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}}
a {{
  color: var(--link);
  text-decoration: none;
  text-underline-offset: 3px;
}}
a:hover {{ color: var(--link-hover); text-decoration: underline; }}
a:focus-visible, button:focus-visible {{
  outline: 2px solid var(--link);
  outline-offset: 2px;
  border-radius: 4px;
}}
code {{
  font-family: var(--mono);
  font-size: 12px;
  background: var(--surface-soft);
  border: 1px solid var(--border);
  padding: 1px 5px;
  border-radius: 5px;
}}
.wrap {{
  max-width: 1280px;
  margin: 0 auto;
  padding: 28px 24px 48px;
}}
.topbar {{
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px 20px;
  margin-bottom: 16px;
}}
.title-group {{
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 12px;
}}
h1 {{
  margin: 0;
  font-size: 24px;
  font-weight: 650;
  letter-spacing: -0.02em;
  line-height: 1.2;
  white-space: nowrap;
}}
h2 {{
  margin: 28px 0 10px;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--ink);
}}
.stamp {{
  font-size: 13px;
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}}
.filters {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}}
.pill {{
  appearance: none;
  font: inherit;
  font-size: 13px;
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink-muted);
  cursor: pointer;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
}}
.pill:hover {{ border-color: var(--border-strong); color: var(--ink); }}
.pill.is-active {{
  background: var(--ink);
  border-color: var(--ink);
  color: #ffffff;
}}
.banner {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  border-radius: var(--radius);
  border: 1px solid var(--border);
  font-size: 13px;
  margin-bottom: 16px;
}}
.banner-main {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  min-width: 0;
  width: 100%;
}}
.banner-label {{ font-weight: 600; }}
.banner-text {{ color: inherit; opacity: 0.92; overflow-wrap: anywhere; }}
.banner-link {{
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
  font-size: 12px;
  color: inherit;
  text-decoration: underline;
  text-underline-offset: 3px;
}}
.banner-ok {{ background: var(--ok-bg); border-color: var(--ok-bd); color: var(--ok-fg); }}
.banner-warn {{ background: var(--warn-bg); border-color: var(--warn-bd); color: var(--warn-fg); }}
.banner-danger {{ background: var(--bad-bg); border-color: var(--bad-bd); color: var(--bad-fg); }}
.banner-neutral {{ background: var(--surface); border-color: var(--border); color: var(--ink-muted); }}
.ic {{ width: 15px; height: 15px; flex: none; }}
.ledger {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
}}
.ledger-cell {{
  padding: 14px 16px;
  border-right: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
  margin: 0 -1px -1px 0;
}}
.ledger-label {{
  font-size: 12px;
  color: var(--ink-muted);
  margin-bottom: 4px;
}}
.ledger-val {{
  font-size: 22px;
  font-weight: 650;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  line-height: 1.2;
}}
.ledger-sub {{
  margin-top: 4px;
  font-size: 12px;
  color: var(--ink-faint);
  font-variant-numeric: tabular-nums;
}}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
}}
.table-wrap {{
  overflow-x: auto;
  scrollbar-color: var(--border-strong) transparent;
}}
table {{
  width: 100%;
  border-collapse: collapse;
  font-variant-numeric: tabular-nums;
}}
th {{
  text-align: left;
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-muted);
  background: var(--surface-soft);
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}}
td {{
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
tr:last-child td {{ border-bottom: none; }}
th.num, td.num {{ text-align: right; white-space: nowrap; }}
.site-row:hover {{ background: var(--surface-soft); }}
.site-row.is-inactive {{ opacity: 0.68; }}
.site-name {{
  font-family: var(--mono);
  font-size: 13px;
  font-weight: 600;
}}
.site-name a {{ color: var(--ink); }}
.site-name a:hover {{ color: var(--link); }}
.site-meta {{
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}}
.num-main {{
  font-size: 14px;
  font-weight: 600;
  line-height: 1.3;
}}
.sub {{
  font-size: 12px;
  color: var(--ink-faint);
  margin-top: 2px;
}}
.ledger-sub .delta:first-child {{ margin-left: 0; }}
.mono {{ font-family: var(--mono); font-size: 12.5px; white-space: nowrap; }}
.mono-sm {{ font-family: var(--mono); font-size: 11.5px; }}
.tag {{
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 500;
  border: 1px solid transparent;
  line-height: 1.45;
  white-space: nowrap;
}}
.tag-neutral {{ background: var(--surface-soft); border-color: var(--border); color: var(--ink-muted); }}
.tag-ok {{ background: var(--ok-bg); border-color: var(--ok-bd); color: var(--ok-fg); }}
.tag-warn {{ background: var(--warn-bg); border-color: var(--warn-bd); color: var(--warn-fg); }}
.tag-danger {{ background: var(--bad-bg); border-color: var(--bad-bd); color: var(--bad-fg); }}
.delta {{ font-size: 12px; font-weight: 500; margin-left: 4px; }}
.delta-up {{ color: var(--ok-fg); }}
.delta-down {{ color: var(--bad-fg); }}
.delta-flat {{ color: var(--ink-faint); }}
.detail-btn {{
  appearance: none;
  background: transparent;
  border: none;
  padding: 2px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  color: var(--ink-muted);
}}
.detail-btn .ic {{ transition: transform 0.16s ease; }}
.detail-btn[aria-expanded="true"] .ic {{ transform: rotate(90deg); }}
.detail-row td {{
  background: var(--surface-soft);
  padding: 10px 16px 12px 24px;
  font-size: 12.5px;
  color: var(--ink-muted);
}}
.det-line {{ margin: 4px 0; line-height: 1.55; }}
.grid-2 {{
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}}
.item-list {{
  list-style: none;
  margin: 0;
  padding: 0;
}}
.item-row {{
  padding: 11px 15px;
  border-bottom: 1px solid var(--border);
}}
.item-row:last-child {{ border-bottom: none; }}
.item-head {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
}}
.item-src {{
  margin-left: auto;
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--ink-faint);
}}
.item-body {{
  font-size: 13px;
  color: var(--ink);
  line-height: 1.5;
  overflow-wrap: anywhere;
}}
.empty {{
  margin: 0;
  padding: 20px 16px;
  font-size: 13px;
  color: var(--ink-faint);
  text-align: center;
}}
footer {{
  margin-top: 28px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
  font-size: 12px;
  color: var(--ink-faint);
  line-height: 1.7;
}}
.cmd-row {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}}
.cmd-code {{
  font-family: var(--mono);
  font-size: 11.5px;
  background: var(--surface);
  border: 1px solid var(--border);
  padding: 5px 8px;
  border-radius: 6px;
  color: var(--ink-muted);
  overflow-x: auto;
  max-width: 100%;
}}
.copy-btn {{
  appearance: none;
  font: inherit;
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink-muted);
  cursor: pointer;
}}
.copy-btn:hover {{ border-color: var(--border-strong); color: var(--ink); }}
@media (max-width: 960px) {{
  .wrap {{ padding: 18px 14px 36px; }}
  .grid-2 {{ grid-template-columns: 1fr; }}
  .banner {{ flex-direction: column; align-items: flex-start; }}
}}
@media (max-width: 640px) {{
  .ledger {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  .ledger-cell:last-child:nth-child(odd) {{ grid-column: 1 / -1; }}
  .banner-main {{ align-items: flex-start; }}
  .banner-main .ic {{ margin-top: 2px; }}
}}
@media print {{
  body {{ background: #fff; }}
  .filters, .cmd-row {{ display: none; }}
}}
</style>
</head>
<body>
<main class="wrap">
  <header class="topbar">
    <div class="title-group">
      <h1>站群总览</h1>
      <span class="stamp">更新于 {_esc(data["generated_at"])} · 基准日 {_esc(data["as_of"])}</span>
    </div>
    <div class="filters" role="group" aria-label="站点筛选">
      <button type="button" class="pill is-active" data-filter="all">全部</button>
      <button type="button" class="pill" data-filter="ads">广告站</button>
      <button type="button" class="pill" data-filter="saas">SaaS</button>
      <button type="button" class="pill" data-filter="issue">仅看异常</button>
    </div>
  </header>

  <section class="banner {gs_cls}" aria-label="Google 算法窗口状态">
    <div class="banner-main">
      {_svg_icon(gs_ic)}
      <span class="banner-label">Google 搜索状态 · {_esc(gs_label)}</span>
      <span class="banner-text">{_esc(gs.get("summary") or "")}</span>
    </div>
    <a class="banner-link" href="{_esc(gs.get("url") or "https://status.search.google.com/")}" target="_blank" rel="noopener noreferrer">官方看板{_svg_icon("ext")}</a>
  </section>

  <section class="ledger" aria-label="核心汇总">
    {ledger_html}
  </section>

  <h2>各站周度健康度</h2>
  <section class="panel">
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>站点</th>
            <th>最新归档</th>
            <th class="num">GSC (7d)</th>
            {ai_header}
            <th class="num">GA4 (7d)</th>
            <th class="num">核心漏斗</th>
            <th>索引抽检</th>
            {extra_headers}
            <th>状态</th>
          </tr>
        </thead>
        <tbody>
          {"".join(site_rows_html)}
        </tbody>
      </table>
    </div>
  </section>

  <div class="grid-2">
    <section>
      <h2>待复盘与待跟进（近 {data["upcoming_days"]} 天）</h2>
      <div class="panel">{cp_html}</div>
    </section>
    <section>
      <h2>异常与配置漂移</h2>
      <div class="panel">{alerts_html}</div>
    </section>
  </div>

  <footer>
    <div>数据源：<code>{_esc(data["registry_path"])}</code> 及各仓库 <code>reports/archive/</code> 与 <code>reports/ops-log.md</code>（周频归档依赖本地 <code>git pull</code>，超过 {data["stale_days"]} 天标黄）{rev_hint}。</div>
    <div class="cmd-row">
      <span>刷新命令：</span>
      <span class="cmd-code" id="refreshCmd">{_esc(refresh_cmd)}</span>
      <button type="button" class="copy-btn" id="copyBtn">复制</button>
    </div>
  </footer>
</main>
<script>
document.querySelectorAll('.pill[data-filter]').forEach(function(btn) {{
  btn.addEventListener('click', function() {{
    var mode = btn.getAttribute('data-filter');
    document.querySelectorAll('.pill[data-filter]').forEach(function(b) {{ b.classList.toggle('is-active', b === btn); }});
    document.querySelectorAll('tr.site-row').forEach(function(row) {{
      var mon = row.getAttribute('data-mon');
      var issue = row.getAttribute('data-issue') === '1';
      var show = mode === 'all' || (mode === 'issue' ? issue : mon === mode);
      row.hidden = !show;
      var detBtn = row.querySelector('.detail-btn');
      if (detBtn && !show) {{
        var det = document.getElementById(detBtn.getAttribute('data-toggle'));
        if (det) det.hidden = true;
        detBtn.setAttribute('aria-expanded', 'false');
      }}
    }});
  }});
}});
document.querySelectorAll('.detail-btn').forEach(function(btn) {{
  btn.addEventListener('click', function() {{
    var det = document.getElementById(btn.getAttribute('data-toggle'));
    if (!det) return;
    var open = det.hidden;
    det.hidden = !open;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }});
}});
var copyBtn = document.getElementById('copyBtn');
if (copyBtn && navigator.clipboard) {{
  copyBtn.addEventListener('click', function() {{
    navigator.clipboard.writeText(document.getElementById('refreshCmd').textContent).then(function() {{
      copyBtn.textContent = '已复制';
      setTimeout(function() {{ copyBtn.textContent = '复制'; }}, 1500);
    }});
  }});
}}
</script>
</body>
</html>
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Generate a minimal offline static HTML (or JSON/Markdown) portfolio dashboard.")
    p.add_argument("--sites-config", help="Path to sites.json (default: $SEO_SITES_CONFIG or ~/.config/site-ops/sites.json)")
    p.add_argument("--claude-seo-config", help="Path to claude-seo google-api.json (pass '' to disable)")
    p.add_argument("--backlinks-db", help="Optional path to backlink-platform backlinks.db (read-only)")
    p.add_argument("--repos-dir", help="Optional directory containing site repos to detect unregistered SEO workflows")
    p.add_argument("--seo-project-config", help="Optional legacy seo-project/config.json")
    p.add_argument("--revenue-file", help=f"Optional manual revenue.json (default: {DEFAULT_REVENUE_FILE} if present; pass '' to disable)")
    p.add_argument("--stale-days", type=int, default=10, help="Archive freshness threshold in days (default: 10)")
    p.add_argument("--upcoming-days", type=int, default=14, help="Checkpoint lookahead window in days (default: 14)")
    p.add_argument("--today", help="Override reference date YYYY-MM-DD (for tests)")
    p.add_argument("--no-network", action="store_true", help="Skip fetching Google Search Status Dashboard")
    p.add_argument("--status-timeout", type=int, default=5, help="Timeout seconds for Google status fetch (default: 5)")
    p.add_argument("--format", choices=["html", "json", "markdown"], default="html", help="Output format (default: html)")
    p.add_argument("--out", help=f"Output file path for html format (default: {DEFAULT_OUTPUT_HTML}); optional for json/markdown")
    p.add_argument("--open", action="store_true", help="Open generated HTML file in default browser (macOS/Linux)")
    return p


def _build_refresh_cmd(args: argparse.Namespace, out_path: Path) -> str:
    parts = [f"python3 {SCRIPT_DIR / 'portfolio_dashboard.py'}"]
    if args.backlinks_db:
        parts.append(f"--backlinks-db {Path(args.backlinks_db).expanduser()}")
    if args.repos_dir:
        parts.append(f"--repos-dir {Path(args.repos_dir).expanduser()}")
    if args.revenue_file:
        parts.append(f"--revenue-file {Path(args.revenue_file).expanduser()}")
    if args.sites_config:
        parts.append(f"--sites-config {Path(args.sites_config).expanduser()}")
    if args.no_network:
        parts.append("--no-network")
    if out_path != DEFAULT_OUTPUT_HTML:
        parts.append(f"--out {out_path}")
    return " ".join(parts)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ref_today: date | None = None
    if args.today:
        try:
            ref_today = date.fromisoformat(args.today)
        except ValueError:
            print(f"错误: --today 须为 YYYY-MM-DD，收到: {args.today}", file=sys.stderr)
            return 2

    reg_path = resolve_registry_path(args.sites_config)
    cs_path: Path | None = DEFAULT_CLAUDE_SEO_CONFIG if args.claude_seo_config is None else (None if args.claude_seo_config == "" else Path(args.claude_seo_config).expanduser())
    bl_path = Path(args.backlinks_db).expanduser() if args.backlinks_db else None
    repos_dir = Path(args.repos_dir).expanduser() if args.repos_dir else None
    legacy_path = Path(args.seo_project_config).expanduser() if args.seo_project_config else None
    rev_path: Path | None = DEFAULT_REVENUE_FILE if args.revenue_file is None else (None if args.revenue_file == "" else Path(args.revenue_file).expanduser())

    try:
        data = build_portfolio_data(
            reg_path,
            claude_seo_path=cs_path,
            backlinks_db_path=bl_path,
            repos_dir=repos_dir,
            seo_project_config_path=legacy_path,
            revenue_path=rev_path,
            stale_days=args.stale_days,
            upcoming_days=args.upcoming_days,
            no_network=args.no_network,
            status_timeout=args.status_timeout,
            today=ref_today,
        )
    except (RegistryError, sqlite3.Error) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        text = json.dumps(data, ensure_ascii=False, indent=2)
    elif args.format == "markdown":
        text = format_markdown(data)
    else:
        out_path = Path(args.out).expanduser() if args.out else DEFAULT_OUTPUT_HTML
        text = render_html(data, _build_refresh_cmd(args, out_path))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"已生成总览页: {out_path}")
        if args.open:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, str(out_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return 0

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"已写出: {out_path}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
