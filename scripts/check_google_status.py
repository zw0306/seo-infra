#!/usr/bin/env python3
"""
Accurately inspect Google Search Status Dashboard (incidents.json) to distinguish:
  - ROLLING_OUT   (FREEZE): active ranking/core/spam rollout
  - DISRUPTION    (FREEZE): active Ranking outage/disruption
  - STABILIZING   (FREEZE): completed within the past N observation days (default: 5)
  - PREANNOUNCED  (CAUTION, NOT FROZEN): preannounced only ("Preannounced..." without "Released...")
  - COMPLETED     (CLEAR): completed beyond the observation window

Unlike naive `end is None` checks, this script inspects `most_recent_update` and all
`updates[].text` entries so preannounced updates are never misclassified as active rollouts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

INCIDENTS_URL = "https://status.search.google.com/incidents.json"
DEFAULT_FALLBACK_PROXY = "http://127.0.0.1:10808"

RANKING_TITLE_RE = re.compile(
    r"\b(core\s+update|spam\s+update|helpful\s+content|ranking|reviews\s+update|link\s+spam)\b",
    re.IGNORECASE,
)
COMPLETED_TEXT_RE = re.compile(
    r"\b(rollout\s+(?:is|was)\s+complete|rollout\s+completed|has\s+finished\s+rolling\s+out|completed\s+rolling\s+out)\b",
    re.IGNORECASE,
)
RELEASED_TEXT_RE = re.compile(
    r"\b(released\s+the\b|rolling\s+out|rollout\s+(?:has\s+)?(?:begun|started)|we(?:'ve|\s+have)\s+released|started\s+rolling\s+out)\b",
    re.IGNORECASE,
)
PREANNOUNCED_TEXT_RE = re.compile(
    r"\b(preannounced|scheduled\s+to\s+be\s+released|will\s+be\s+released|upcoming)\b",
    re.IGNORECASE,
)


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_ranking_incident(incident: dict[str, Any]) -> bool:
    service = (incident.get("service_name") or "").strip().lower()
    if service == "ranking":
        return True
    desc = incident.get("external_desc") or ""
    return bool(RANKING_TITLE_RE.search(desc))


def classify_incident(
    incident: dict[str, Any],
    now_utc: datetime | None = None,
    observe_days: int = 5,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    updates = incident.get("updates") or []
    latest = incident.get("most_recent_update") or (updates[0] if updates else {})

    latest_status = (latest.get("status") or "").strip().upper()
    latest_text = (latest.get("text") or "").strip()
    latest_when = latest.get("when") or latest.get("modified") or latest.get("created")
    all_texts = " ".join((u.get("text") or "") for u in updates)
    if latest_text and latest_text not in all_texts:
        all_texts = f"{all_texts} {latest_text}".strip()

    end_str = incident.get("end")
    end_dt = parse_iso_utc(end_str)
    status_impact = (incident.get("status_impact") or "").strip().upper()

    days_since_end: float | None = None
    state = "ACTIVE_UNKNOWN"
    freeze = False

    if end_dt is not None or latest_status == "AVAILABLE" or COMPLETED_TEXT_RE.search(latest_text):
        effective_end = end_dt or parse_iso_utc(latest_when)
        if effective_end is not None:
            days_since_end = round((now - effective_end).total_seconds() / 86400.0, 2)
        if days_since_end is not None and 0 <= days_since_end <= observe_days:
            state = "STABILIZING"
            freeze = True
        else:
            state = "COMPLETED"
            freeze = False
    else:
        has_released = bool(RELEASED_TEXT_RE.search(all_texts))
        has_preannounced = bool(PREANNOUNCED_TEXT_RE.search(all_texts))
        if has_released:
            state = "ROLLING_OUT"
            freeze = True
        elif has_preannounced:
            state = "PREANNOUNCED"
            freeze = False
        elif status_impact in {"SERVICE_DISRUPTION", "SERVICE_OUTAGE"}:
            state = "DISRUPTION"
            freeze = True
        else:
            state = "ACTIVE_UNKNOWN"
            freeze = False

    uri = incident.get("uri") or ""
    url = f"https://status.search.google.com/{uri.lstrip('/')}" if uri else INCIDENTS_URL

    return {
        "id": incident.get("id", ""),
        "title": incident.get("external_desc") or "(untitled)",
        "service": incident.get("service_name") or "",
        "state": state,
        "freeze": freeze,
        "begin": incident.get("begin"),
        "end": end_str,
        "days_since_end": days_since_end,
        "status_impact": status_impact,
        "latest_status": latest_status,
        "latest_when": latest_when,
        "latest_text": latest_text,
        "updates_count": len(updates),
        "url": url,
    }


def evaluate_window(
    incidents: list[dict[str, Any]],
    now_utc: datetime | None = None,
    observe_days: int = 5,
    limit: int = 5,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    ranking = [inc for inc in incidents if is_ranking_incident(inc)]
    classified = [classify_incident(inc, now_utc=now, observe_days=observe_days) for inc in ranking[:limit]]

    rolling = [c for c in classified if c["state"] in {"ROLLING_OUT", "DISRUPTION"}]
    stabilizing = [c for c in classified if c["state"] == "STABILIZING"]
    preannounced = [c for c in classified if c["state"] == "PREANNOUNCED"]
    unknown = [c for c in classified if c["state"] == "ACTIVE_UNKNOWN"]

    if rolling:
        verdict = "FREEZE_ROLLING_OUT"
        freeze = True
        summary = f"Active rollout/disruption in progress: {', '.join(c['title'] for c in rolling)}"
    elif stabilizing:
        verdict = "FREEZE_STABILIZING"
        freeze = True
        summary = (
            f"Within {observe_days}-day post-rollout stabilization window: "
            + ", ".join(f"{c['title']} ({c['days_since_end']}d ago)" for c in stabilizing)
        )
    elif preannounced:
        verdict = "CAUTION_PREANNOUNCED"
        freeze = False
        summary = (
            "No active rollout; preannounced update pending (not yet rolling out): "
            + ", ".join(c["title"] for c in preannounced)
        )
    elif unknown:
        verdict = "CAUTION_UNKNOWN"
        freeze = False
        summary = f"Open incident needs manual review: {', '.join(c['title'] for c in unknown)}"
    else:
        verdict = "CLEAR"
        freeze = False
        latest_done = classified[0] if classified else None
        if latest_done:
            summary = (
                f"Clear window. Latest completed: {latest_done['title']} "
                f"({latest_done['days_since_end']}d ago)."
            )
        else:
            summary = "Clear window. No recent Ranking incidents."

    return {
        "checked_at_utc": now.isoformat(),
        "observe_days": observe_days,
        "verdict": verdict,
        "freeze": freeze,
        "summary": summary,
        "incidents": classified,
    }


def _fetch_via_curl(url: str, proxy: str | None, timeout: int) -> list[dict[str, Any]]:
    cmd = ["curl", "-sSL", "--fail", "--max-time", str(timeout)]
    if proxy:
        cmd.extend(["-x", proxy])
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def _fetch_via_urllib(url: str, proxy: str | None, timeout: int) -> list[dict[str, Any]]:
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "seo-infra-status-check/1.0"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_proxy_reachable(proxy_url: str, timeout: float = 0.25) -> bool:
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def fetch_incidents(proxy: str | None = None, timeout: int = 10) -> list[dict[str, Any]]:
    env_proxy = (
        proxy
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    attempts: list[str | None] = []
    if env_proxy:
        attempts.append(env_proxy)
    elif _is_proxy_reachable(DEFAULT_FALLBACK_PROXY):
        attempts.append(DEFAULT_FALLBACK_PROXY)
    attempts.append(None)

    last_err: Exception | None = None
    for candidate_proxy in attempts:
        try:
            return _fetch_via_curl(INCIDENTS_URL, candidate_proxy, timeout)
        except Exception as err:
            last_err = err
        try:
            return _fetch_via_urllib(INCIDENTS_URL, candidate_proxy, timeout)
        except (Exception, ssl.SSLError) as err:
            last_err = err

    raise RuntimeError(f"Failed to fetch {INCIDENTS_URL}: {last_err}")


def format_report(result: dict[str, Any]) -> str:
    icon = "🔴" if result["freeze"] else ("🟡" if result["verdict"].startswith("CAUTION") else "🟢")
    lines = [
        f"{icon} Google Search Algorithm Window: {result['verdict']} (freeze={result['freeze']})",
        f"Checked at (UTC): {result['checked_at_utc']} | Observe window: {result['observe_days']}d",
        f"Summary: {result['summary']}",
        "",
        "Recent Ranking Incidents:",
    ]
    for inc in result["incidents"]:
        end_label = inc["end"] or "None"
        days_label = f" ({inc['days_since_end']}d ago)" if inc["days_since_end"] is not None else ""
        lines.append(
            f"- [{inc['state']}] {inc['title']} | begin={inc['begin']} | end={end_label}{days_label}"
        )
        lines.append(f"  url: {inc['url']}")
        lines.append(f"  latest ({inc['latest_status']} @ {inc['latest_when']}): {inc['latest_text']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check Google Search Status Dashboard algorithm rollout window accurately."
    )
    parser.add_argument("--observe-days", type=int, default=5, help="Post-rollout freeze observation days (default: 5)")
    parser.add_argument("--limit", type=int, default=5, help="Recent Ranking incidents to display (default: 5)")
    parser.add_argument("--proxy", default=None, help="Optional HTTP/HTTPS proxy URL")
    parser.add_argument("--timeout", type=int, default=12, help="HTTP timeout seconds (default: 12)")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument(
        "--fail-on-freeze",
        action="store_true",
        help="Exit with code 2 when freeze=True (ROLLING_OUT / DISRUPTION / STABILIZING)",
    )
    args = parser.parse_args()

    try:
        incidents = fetch_incidents(proxy=args.proxy, timeout=args.timeout)
    except Exception as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    result = evaluate_window(incidents, observe_days=args.observe_days, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_report(result))

    if args.fail_on_freeze and result["freeze"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
