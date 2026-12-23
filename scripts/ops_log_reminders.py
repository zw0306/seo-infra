#!/usr/bin/env python3
"""
ops_log_reminders.py — Unified Ops Log Discovery & Due Review Checkpoint Scanner.

Responsibility:
  Read-only scanner that discovers a repository's ops/decision log using the
  portfolio-wide unified path precedence and extracts pending review checkpoints
  marked with `⏳ 待复盘 (YYYY-MM-DD)` (or `PENDING REVIEW (YYYY-MM-DD)`).
  Splits items into due/overdue (<= today) and upcoming (within N days) for
  Telegram weekly summaries and Markdown weekly reports without ever mutating the log.

Discovery precedence:
  1. reports/ops-log.md          (unified portfolio standard)
  2. reports/archive/ops-log.md
  3. docs/seo-action-log.md      (legacy Astro/Wiki convention)
  4. seo/log.md + seo/backlog.md (legacy autopilot convention)

Examples:
  python3 scripts/ops_log_reminders.py --repo-dir /path/to/repo --format telegram
  python3 scripts/ops_log_reminders.py --repo-dir /path/to/repo --format markdown
  python3 scripts/ops_log_reminders.py --repo-dir /path/to/repo --format json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

LOG_CANDIDATES = [
    "reports/ops-log.md",
    "reports/archive/ops-log.md",
    "docs/seo-action-log.md",
    "seo/log.md",
]

# Matches: ⏳ 待复盘 (2026-12-15) | ⏳ 待跟进（2026-12-15） | PENDING REVIEW (2026-12-15) | [REVIEW 2026-12-15]
REVIEW_TAG_RE = re.compile(
    r"(?:⏳\s*待(?:复盘|跟进)\s*[（(]\s*(\d{4}-\d{2}-\d{2})\s*[）)]|"
    r"PENDING\s+REVIEW\s*[（(]\s*(\d{4}-\d{2}-\d{2})\s*[）)]|"
    r"\[REVIEW\s+(\d{4}-\d{2}-\d{2})\])",
    re.IGNORECASE,
)

ROW_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def discover_ops_log_files(repo_dir: Path) -> list[Path]:
    """Return primary ops log file (plus seo/backlog.md when using legacy seo/log.md)."""
    for rel in LOG_CANDIDATES:
        p = repo_dir / rel
        if p.exists() and p.is_file():
            files = [p]
            if rel == "seo/log.md":
                backlog = repo_dir / "seo/backlog.md"
                if backlog.exists() and backlog.is_file():
                    files.append(backlog)
            return files
    backlog = repo_dir / "seo/backlog.md"
    if backlog.exists() and backlog.is_file():
        return [backlog]
    return []


def _clean_snippet(raw: str, max_len: int = 110) -> str:
    text = re.sub(r"<br\s*/?>", "；", raw, flags=re.IGNORECASE)
    text = re.sub(r"\*\*|__|~~", "", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\|", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" :：-—;；")
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def escape_telegram_markdown(text: str) -> str:
    """Escape characters that break Telegram legacy Markdown parse_mode outside backticks."""
    parts = text.split("`")
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("_", "\\_").replace("*", "\\*").replace("[", "\\[")
    return "`".join(parts)


def extract_checkpoints_from_text(
    content: str,
    source_label: str,
    today: date | None = None,
    upcoming_days: int = 7,
) -> dict[str, Any]:
    """Parse all pending review checkpoints from a markdown log file."""
    ref_today = today or date.today()
    horizon = ref_today + timedelta(days=upcoming_days)

    due: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []

    for line_no, line in enumerate(content.splitlines(), 1):
        matches = list(REVIEW_TAG_RE.finditer(line))
        if not matches:
            continue

        # Grab leading action date if present on the same table row or bullet
        row_date_m = ROW_DATE_RE.search(line[: matches[0].start()])
        origin_date = row_date_m.group(1) if row_date_m else ""

        for idx, m in enumerate(matches):
            date_str = m.group(1) or m.group(2) or m.group(3)
            try:
                due_d = date.fromisoformat(date_str)
            except ValueError:
                continue

            # Extract text right after this tag until the next tag or end of cell/line
            tail_start = m.end()
            tail_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
            tail = line[tail_start:tail_end]
            # Stop at markdown table cell delimiter if present
            if "|" in tail:
                tail = tail.split("|", 1)[0]
            snippet = _clean_snippet(tail)
            if not snippet:
                snippet = _clean_snippet(line[: m.start()])

            delta_days = (due_d - ref_today).days
            item = {
                "review_date": date_str,
                "origin_date": origin_date,
                "days_until": delta_days,
                "overdue_days": max(0, -delta_days),
                "summary": snippet,
                "source": source_label,
                "line": line_no,
            }
            if due_d <= ref_today:
                due.append(item)
            elif due_d <= horizon:
                upcoming.append(item)
            else:
                later.append(item)

    due.sort(key=lambda x: (x["review_date"], x["line"]))
    upcoming.sort(key=lambda x: (x["review_date"], x["line"]))
    later.sort(key=lambda x: (x["review_date"], x["line"]))

    return {
        "as_of": ref_today.isoformat(),
        "upcoming_days": upcoming_days,
        "due": due,
        "upcoming": upcoming,
        "later_count": len(later),
    }


def scan_repo_ops_logs(
    repo_dir: str | Path,
    today: date | None = None,
    upcoming_days: int = 7,
) -> dict[str, Any]:
    """Discover and scan a repository's ops log(s) for review reminders."""
    root = Path(repo_dir)
    files = discover_ops_log_files(root)
    ref_today = today or date.today()
    merged_due: list[dict[str, Any]] = []
    merged_upcoming: list[dict[str, Any]] = []
    later_count = 0
    scanned: list[str] = []

    for fpath in files:
        rel = str(fpath.relative_to(root))
        scanned.append(rel)
        res = extract_checkpoints_from_text(
            fpath.read_text(encoding="utf-8"),
            source_label=rel,
            today=ref_today,
            upcoming_days=upcoming_days,
        )
        merged_due.extend(res["due"])
        merged_upcoming.extend(res["upcoming"])
        later_count += res["later_count"]

    merged_due.sort(key=lambda x: (x["review_date"], x["source"], x["line"]))
    merged_upcoming.sort(key=lambda x: (x["review_date"], x["source"], x["line"]))

    return {
        "as_of": ref_today.isoformat(),
        "scanned_files": scanned,
        "due": merged_due,
        "upcoming": merged_upcoming,
        "later_count": later_count,
    }


def format_telegram_reminders(scan: dict[str, Any], max_items: int = 5) -> str:
    """Format compact Telegram-safe Markdown snippet (empty string if nothing due/upcoming)."""
    due = scan.get("due") or []
    upcoming = scan.get("upcoming") or []
    if not due and not upcoming:
        return ""

    lines = ["─────────────────────", "📌 *复盘检查点提醒*"]
    for item in due[:max_items]:
        overdue = f"逾期{item['overdue_days']}天" if item["overdue_days"] > 0 else "今日到期"
        summary = escape_telegram_markdown(item["summary"])
        lines.append(f"• 🔴 `{item['review_date']}` ({overdue}) {summary}")

    rem = max(0, max_items - len(due))
    for item in upcoming[:rem]:
        summary = escape_telegram_markdown(item["summary"])
        lines.append(f"• ⏳ `{item['review_date']}` ({item['days_until']}天后) {summary}")

    if scan.get("scanned_files"):
        src = ", ".join(f"`{f}`" for f in scan["scanned_files"])
        lines.append(f"台账：{src}")
    return "\n".join(lines)


def format_markdown_reminders(scan: dict[str, Any], section_num: str | None = None) -> str:
    """Format full Markdown section for weekly report attachment."""
    due = scan.get("due") or []
    upcoming = scan.get("upcoming") or []
    if not due and not upcoming:
        return ""

    heading = f"## {section_num}. 📌 复盘检查点提醒" if section_num else "## 📌 复盘检查点提醒"
    src_note = ", ".join(f"`{f}`" for f in (scan.get("scanned_files") or []))
    lines = [
        heading,
        "",
        f"> 扫描台账：{src_note}（基准日 `{scan.get('as_of')}`）",
        "",
        "| 状态 | 复盘日期 | 原改动日 | 复盘内容 | 来源 |",
        "|---|---|---|---|---|",
    ]
    for item in due:
        badge = f"🔴 逾期 {item['overdue_days']} 天" if item["overdue_days"] > 0 else "🔴 今日到期"
        safe_summary = item["summary"].replace("|", "\\|")
        lines.append(
            f"| {badge} | `{item['review_date']}` | `{item['origin_date'] or '—'}` | "
            f"{safe_summary} | `{item['source']}#L{item['line']}` |"
        )
    for item in upcoming:
        badge = f"⏳ {item['days_until']} 天后"
        safe_summary = item["summary"].replace("|", "\\|")
        lines.append(
            f"| {badge} | `{item['review_date']}` | `{item['origin_date'] or '—'}` | "
            f"{safe_summary} | `{item['source']}#L{item['line']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repo ops logs for due/upcoming review checkpoints.")
    parser.add_argument("--repo-dir", default=".", help="Repository root directory")
    parser.add_argument("--as-of", default=None, help="Reference date YYYY-MM-DD (default: today)")
    parser.add_argument("--upcoming-days", type=int, default=7, help="Lookahead days for upcoming reminders")
    parser.add_argument("--format", default="markdown", choices=["markdown", "telegram", "json"])
    args = parser.parse_args(argv)

    ref_today = date.fromisoformat(args.as_of) if args.as_of else date.today()
    scan = scan_repo_ops_logs(args.repo_dir, today=ref_today, upcoming_days=args.upcoming_days)

    if args.format == "json":
        print(json.dumps(scan, ensure_ascii=False, indent=2))
    elif args.format == "telegram":
        out = format_telegram_reminders(scan)
        if out:
            print(out)
    else:
        out = format_markdown_reminders(scan)
        if out:
            print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
