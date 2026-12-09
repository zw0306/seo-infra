#!/usr/bin/env python3
"""Unit tests for ops_log_reminders.py and GA4 Ops integration in seo_weekly_summary.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import ops_log_reminders as rem
import seo_weekly_summary as summary


class TestOpsLogReminders(unittest.TestCase):
    def test_discovery_prefers_unified_reports_ops_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs/seo-action-log.md").write_text("legacy", encoding="utf-8")
            (root / "reports").mkdir()
            (root / "reports/ops-log.md").write_text("unified", encoding="utf-8")
            files = rem.discover_ops_log_files(root)
            self.assertEqual([f.relative_to(root).as_posix() for f in files], ["reports/ops-log.md"])

    def test_discovery_falls_back_to_legacy_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "seo").mkdir()
            (root / "seo/log.md").write_text("log", encoding="utf-8")
            (root / "seo/backlog.md").write_text("backlog", encoding="utf-8")
            files = rem.discover_ops_log_files(root)
            self.assertEqual(
                [f.relative_to(root).as_posix() for f in files],
                ["seo/log.md", "seo/backlog.md"],
            )

    def test_extract_due_and_upcoming_checkpoints(self):
        sample = """
| `2026-12-01` | Test | Scope | **⏳ 待复盘 (2026-12-08)**：检查移动端 play_again 转化 |
| `2026-12-08` | UX | Scope | **⏳ 待复盘 (2026-12-15)**：复查 `dive_complete` 与 /noillirk/ 点击<br>**✅ 已闭环**：互推已下线 |
| `2026-12-09` | Future | Scope | **⏳ 待复盘 (2027-01-10)**：长期观察项 |
"""
        res = rem.extract_checkpoints_from_text(sample, "reports/ops-log.md", today=date(2026, 12, 9), upcoming_days=7)
        self.assertEqual(len(res["due"]), 1)
        self.assertEqual(res["due"][0]["review_date"], "2026-12-08")
        self.assertEqual(res["due"][0]["overdue_days"], 1)
        self.assertEqual(len(res["upcoming"]), 1)
        self.assertEqual(res["upcoming"][0]["review_date"], "2026-12-15")
        self.assertEqual(res["upcoming"][0]["days_until"], 6)
        self.assertEqual(res["later_count"], 1)

        tg = rem.format_telegram_reminders(res)
        self.assertIn("2026-12-08", tg)
        self.assertIn("play\\_again", tg)  # underscores outside backticks escaped for Telegram legacy Markdown
        self.assertIn("2026-12-15", tg)

        md = rem.format_markdown_reminders(res, section_num="11")
        self.assertIn("## 11. 📌 复盘检查点提醒", md)
        self.assertIn("逾期 1 天", md)
        self.assertIn("6 天后", md)

    def test_build_ga4_ops_section_and_footer_insertion(self):
        ga4_ops = {
            "overview": {"summary": {"totalRevenue": {"current": 16.63, "delta_pct": 9.2}}},
            "by_device": {
                "rows": [
                    {"deviceCategory": "desktop", "sessions": 9488, "engagementRate_pct": 72.5},
                    {"deviceCategory": "mobile", "sessions": 6285, "engagementRate_pct": 64.12},
                ]
            },
            "ai_referrals": {"summary": {"ai_sessions": 49, "ai_share_of_total_pct": 0.31, "ai_engagement_rate_pct": 57.14}},
            "funnel": {
                "steps": [
                    {"event": "page_view", "users": 10337, "cum_conv_pct": 100.0},
                    {"event": "dive_start", "users": 6790, "cum_conv_pct": 65.69},
                    {"event": "dive_complete", "users": 4665, "cum_conv_pct": 45.13},
                ],
                "biggest_dropoff": {"from": "page_view", "to": "dive_start", "drop_pct": 34.31},
            },
            "promo_funnel": {
                "steps": [
                    {"event": "promo_impression", "users": 7931, "step_conv_pct": 100.0},
                    {"event": "promo_click", "users": 20, "step_conv_pct": 0.25},
                ]
            },
        }
        sec = summary.build_ga4_ops_section(ga4_ops)
        self.assertIn("桌面 9,488会话(互动72.5%)", sec)
        self.assertIn("`dive_complete`(4,665)", sec)
        self.assertIn("CTR 0.25%", sec)
        self.assertIn("AI 来源：49 会话", sec)
        self.assertIn("$16.63", sec)

        base_msg = "Header\n─────────────────────\n完整报告见附件 👆"
        combined = summary._append_section_before_footer(base_msg, sec)
        self.assertTrue(combined.endswith("完整报告见附件 👆"))
        self.assertIn("GA4 精细化运营快照", combined)


if __name__ == "__main__":
    unittest.main()
