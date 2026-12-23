#!/usr/bin/env python3
"""Unit tests for ops_log_reminders.py and GA4 Ops integration in seo_weekly_summary.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import ops_anomalies as anom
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

    def test_detect_ops_anomalies_and_formatting(self):
        ga4_ops = {
            "overview": {
                "summary": {
                    "sessions": {"current": 1500, "previous": 2000, "delta_pct": -25.0},
                    "engagementRate_pct": {"current": 46.5, "previous": 53.7, "delta_pp": -7.2},
                    "totalRevenue": {"current": 12.0, "previous": 20.0, "delta_pct": -40.0},
                }
            },
            "by_device": {
                "rows": [
                    {"deviceCategory": "desktop", "sessions": 900, "engagementRate_pct": 72.5},
                    {"deviceCategory": "mobile", "sessions": 600, "engagementRate_pct": 64.1},
                ]
            },
            "funnel": {
                "steps": [
                    {"event": "page_view", "users": 214, "drop_pct": 0.0},
                    {"event": "sign_up", "users": 11, "drop_pct": 94.86},
                    {"event": "begin_checkout", "users": 0, "drop_pct": 100.0},
                ]
            },
            "promo_funnel": {
                "steps": [
                    {"event": "promo_impression", "users": 5000, "step_conv_pct": 100.0},
                    {"event": "promo_click", "users": 10, "step_conv_pct": 0.20},
                ]
            },
        }
        reminders = {"due": [{"review_date": "2026-12-08", "overdue_days": 2, "summary": "check play_again"}]}
        alerts = anom.detect_ops_anomalies(ga4_ops, reminders)
        codes = {a["code"] for a in alerts}
        self.assertEqual(
            codes,
            {"traffic_drop", "engagement_drop", "revenue_drop", "device_gap", "funnel_steep_drop", "promo_low_ctr", "overdue_review"},
        )
        # P0 alerts must sort before P1
        severities = [a["severity"] for a in alerts]
        self.assertEqual(severities, sorted(severities, key=lambda s: 0 if s == "P0" else 1))

        tg = anom.format_telegram_anomalies(alerts)
        self.assertIn("本周异常标红", tg)
        self.assertIn("🔴", tg)
        md = anom.format_markdown_anomalies(alerts, section_num="10")
        self.assertIn("## 10. 🚨 本周异常标红", md)
        self.assertIn("`begin_checkout`", md)

    def test_detect_ops_anomalies_silent_when_healthy(self):
        healthy = {
            "overview": {
                "summary": {
                    "sessions": {"current": 3000, "previous": 2500, "delta_pct": 20.0},
                    "engagementRate_pct": {"current": 72.0, "previous": 68.0, "delta_pp": 4.0},
                    "totalRevenue": {"current": 20.0, "previous": 18.0, "delta_pct": 11.1},
                }
            },
            "by_device": {
                "rows": [
                    {"deviceCategory": "desktop", "sessions": 1600, "engagementRate_pct": 73.0},
                    {"deviceCategory": "mobile", "sessions": 1400, "engagementRate_pct": 71.0},
                ]
            },
            "funnel": {
                "steps": [
                    {"event": "page_view", "users": 2500, "drop_pct": 0.0},
                    {"event": "quiz_start", "users": 2000, "drop_pct": 20.0},
                    {"event": "quiz_complete", "users": 1900, "drop_pct": 5.0},
                ]
            },
        }
        self.assertEqual(anom.detect_ops_anomalies(healthy, {"due": []}), [])
        self.assertEqual(anom.format_telegram_anomalies([]), "")

    def test_detect_adsense_monetization_anomalies(self):
        ga4_ops = {
            "ad_monetization": {
                "has_ad_data": True,
                "summary": {"publisherAdImpressions": 10000, "ecpm": 1.00},
                "by_unit": [
                    {"adUnitName": "(not set)", "publisherAdImpressions": 4000, "totalAdRevenue": 7.50, "ecpm": 1.88},
                    {"adUnitName": "below-game-horiz", "publisherAdImpressions": 4500, "totalAdRevenue": 1.35, "ecpm": 0.30},
                ],
                "top_country_detail": {
                    "country": "United States",
                    "sessions": 2000,
                    "by_os": [
                        {"operatingSystem": "Chrome OS", "sessions": 650, "imp_per_session": 0.55, "session_rpm": 0.20},
                        {"operatingSystem": "iOS", "sessions": 800, "imp_per_session": 1.60, "session_rpm": 2.10},
                    ],
                },
            }
        }
        alerts = anom.detect_ops_anomalies(ga4_ops, {"due": []})
        codes = {a["code"] for a in alerts}
        self.assertEqual(codes, {"low_ecpm_unit", "low_fill_os"})
        md = anom.format_markdown_anomalies(alerts, section_num="9")
        self.assertIn("below-game-horiz", md)
        self.assertIn("Chrome OS", md)

    def test_generate_weekly_markdown_renders_anomalies_and_reminders(self):
        script = Path(__file__).resolve().parent.parent / "scripts" / "generate_weekly_markdown.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gsc_this = root / "gsc_this.json"
            gsc_last = root / "gsc_last.json"
            ga4_ops = root / "ga4_ops.json"
            out_md = root / "out.md"
            (root / "reports").mkdir()
            (root / "reports/ops-log.md").write_text(
                "| 2026-12-01 | UI | tweak | ⏳ 待复盘 (2026-12-05) 检查转化率 |\n",
                encoding="utf-8",
            )
            gsc_payload = {
                "date_range": {"start": "2026-12-03", "end": "2026-12-09"},
                "totals": {"clicks": 100, "impressions": 1000, "ctr": 10.0, "position": 5.0},
                "rows": [
                    {"query": "sample tool", "page": "https://example.com/", "clicks": 100, "impressions": 1000, "ctr": 10.0, "position": 5.0}
                ],
            }
            gsc_this.write_text(json.dumps(gsc_payload), encoding="utf-8")
            gsc_last.write_text(json.dumps(gsc_payload), encoding="utf-8")
            ga4_ops.write_text(
                json.dumps(
                    {
                        "overview": {
                            "summary": {
                                "sessions": {"current": 600, "previous": 1000, "delta_pct": -40.0},
                                "engagementRate_pct": {"current": 70.0, "previous": 71.0, "delta_pp": -1.0},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--gsc-this", str(gsc_this),
                    "--gsc-last", str(gsc_last),
                    "--ga4-ops-json", str(ga4_ops),
                    "--ops-log-dir", str(root),
                    "--domain", "example.com",
                    "--out", str(out_md),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            text = out_md.read_text(encoding="utf-8")
            self.assertNotIn("name 'sys' is not defined", text)
            self.assertNotIn("复盘检查点扫描失败", text)
            self.assertNotIn("规则异常标红生成失败", text)
            self.assertIn("本周异常标红", text)
            self.assertIn("复盘检查点提醒", text)


if __name__ == "__main__":
    unittest.main()
