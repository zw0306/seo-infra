#!/usr/bin/env python3
"""Unit tests for scripts/portfolio_dashboard.py and 待跟进 checkpoint support."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ops_log_reminders as rem  # noqa: E402
import portfolio_dashboard as pdash  # noqa: E402


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


class TestPortfolioDashboard(unittest.TestCase):
    def test_ops_log_matches_follow_up_tag(self):
        md = "| `2026-12-15` | Fix | Scope | **⏳ 待跟进 (2026-12-18)**：观察核心页收录 |\n"
        res = rem.extract_checkpoints_from_text(md, "reports/ops-log.md", today=date(2026, 12, 17), upcoming_days=7)
        self.assertEqual(len(res["upcoming"]), 1)
        self.assertEqual(res["upcoming"][0]["review_date"], "2026-12-18")
        self.assertIn("观察核心页收录", res["upcoming"][0]["summary"])

    def test_build_and_render_html_with_escaping_wow_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repos = t / "repos"

            # Site A: full ga4-ops + previous GSC archive + XSS payload in ops-log
            a = repos / "site-a"
            (a / ".github/workflows").mkdir(parents=True)
            (a / ".github/workflows/seo-weekly-report.yml").write_text("name: r\n", encoding="utf-8")
            (a / ".github/workflows/seo-monitor.yml").write_text("name: m\n", encoding="utf-8")
            (a / "reports").mkdir(parents=True)
            (a / "reports/ops-log.md").write_text(
                "| `2026-12-01` | x | y | ⏳ 待复盘 (2026-12-15)：<script>alert(1)</script>检查漏斗 |\n"
                "| `2026-12-15` | x | y | ⏳ 待跟进 (2026-12-19)：核查收录 |\n",
                encoding="utf-8",
            )
            _write_json(a / "reports/archive/2026-12-04/gsc.json", {"totals": {"clicks": 1000, "impressions": 5000, "ctr": 20.0, "position": 5.0}})
            _write_json(a / "reports/archive/2026-12-11/gsc.json", {"totals": {"clicks": 1200, "impressions": 6000, "ctr": 20.0, "position": 4.2}, "date_range": {"start": "2026-12-02", "end": "2026-12-08"}})
            _write_json(a / "reports/archive/2026-12-11/ga4-ops.json", {
                "overview": {"summary": {
                    "sessions": {"current": 500, "previous": 1000, "delta_pct": -50.0},
                    "engagementRate_pct": {"current": 65.0, "delta_pp": -2.0},
                }},
                "ai_referrals": {"summary": {"ai_sessions": 12, "ai_share_of_total_pct": 2.4}},
                "funnel": {"steps": [
                    {"step": 1, "event": "page_view", "users": 400, "step_conv_pct": 100.0, "cum_conv_pct": 100.0},
                    {"step": 2, "event": "game_complete", "users": 200, "step_conv_pct": 50.0, "cum_conv_pct": 50.0},
                ]},
                "promo_funnel": {"steps": [
                    {"step": 1, "event": "promo_impression", "users": 500, "step_conv_pct": 100.0},
                    {"step": 2, "event": "promo_click", "users": 1, "step_conv_pct": 0.2},
                ]},
            })
            _write_json(a / "reports/archive/2026-12-11/inspection.json", {"total": 4, "summary": {"pass": 3, "fail": 0, "neutral": 1, "error": 0}})

            # Site B: stale archive with legacy ga4.json only, no prev GSC archive (should NOT skew portfolio WoW delta)
            b = repos / "site-b"
            (b / ".github/workflows").mkdir(parents=True)
            (b / ".github/workflows/seo-weekly-report.yml").write_text("name: r\n", encoding="utf-8")
            (b / "reports").mkdir(parents=True)
            (b / "reports/ops-log.md").write_text("# log\n", encoding="utf-8")
            _write_json(b / "reports/archive/2026-12-01/gsc.json", {"totals": {"clicks": 300, "impressions": 2000}})
            _write_json(b / "reports/archive/2026-12-01/ga4.json", {"totals": {"sessions": 150}})

            reg = t / "sites.json"
            _write_json(reg, {
                "sites": {
                    "a.example": {"repo": str(a), "archetype": "free-game-adsense", "ga4_property_id": "111", "goal_event": "game_complete"},
                    "b.example": {"repo": str(b), "archetype": "paid-saas-subscription", "ga4_property_id": "222"},
                }
            })

            db = t / "backlinks.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, domain TEXT, is_active INTEGER)")
            con.execute("CREATE TABLE submissions (id INTEGER PRIMARY KEY, project_id INTEGER, status TEXT, submitted_at TEXT, created_at TEXT, used_author_email TEXT)")
            con.execute("INSERT INTO projects VALUES (1, 'a.example', 1)")
            con.executemany(
                "INSERT INTO submissions (project_id, status, submitted_at, created_at, used_author_email) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, "live", "2026-12-15T10:00:00", "2026-12-15T10:00:00", "PRIVATE@EXAMPLE.COM"),
                    (1, "pending_moderation", "2026-12-16T10:00:00", "2026-12-16T10:00:00", "PRIVATE@EXAMPLE.COM"),
                    (1, "live", "2026-11-01T10:00:00", "2026-11-01T10:00:00", "PRIVATE@EXAMPLE.COM"),
                ],
            )
            con.commit()
            con.close()

            rev = t / "revenue.json"
            _write_json(rev, {
                "currency": "USD",
                "periods": {
                    "2026-11": {"a.example": {"ads": 100}},
                    "2026-12": {"a.example": {"ads": 120}, "b.example": {"saas": 80}},
                },
            })

            data = pdash.build_portfolio_data(
                reg,
                claude_seo_path=None,
                backlinks_db_path=db,
                repos_dir=repos,
                revenue_path=rev,
                no_network=True,
                today=date(2026, 12, 17),
            )
            # Total GSC clicks includes both sites (1200+300=1500), while WoW delta uses only matched site A (+20%)
            self.assertEqual(data["totals"]["gsc_clicks"], 1500)
            self.assertEqual(data["totals"]["gsc_clicks_delta_pct"], 20.0)
            self.assertEqual(data["totals"]["ga4_sessions"], 650)
            self.assertEqual(data["totals"]["ga4_sessions_delta_pct"], -50.0)
            self.assertEqual(data["totals"]["due_checkpoints"], 1)
            self.assertEqual(data["totals"]["upcoming_checkpoints"], 1)
            self.assertEqual(data["totals"]["backlinks_live"], 2)
            self.assertEqual(data["totals"]["backlinks_pending"], 1)
            self.assertEqual(data["totals"]["backlinks_recent_7d"], 2)
            self.assertEqual(data["revenue_summary"]["total"], 200.0)
            self.assertEqual(data["revenue_summary"]["delta_pct"], 100.0)

            site_b = next(s for s in data["sites"] if s["domain"] == "b.example")
            self.assertEqual(site_b["ga4"]["source"], "ga4_organic")
            self.assertTrue(site_b["is_stale"])

            html_out = pdash.render_html(data, "python3 scripts/portfolio_dashboard.py")
            self.assertNotIn("<script>alert(1)</script>", html_out)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
            self.assertNotIn("PRIVATE@EXAMPLE.COM", html_out)
            self.assertIn("仅自然流量", html_out)
            self.assertIn("$200.00", html_out)

    def test_surfaces_gsc_error_and_inspection_error_honestly(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo = t / "r"
            (repo / ".github/workflows").mkdir(parents=True)
            (repo / ".github/workflows/seo-weekly-report.yml").write_text("name: r\n", encoding="utf-8")
            (repo / ".github/workflows/seo-monitor.yml").write_text("name: m\n", encoding="utf-8")
            (repo / "reports").mkdir(parents=True)
            (repo / "reports/ops-log.md").write_text("# log\n", encoding="utf-8")
            _write_json(repo / "reports/archive/2026-12-16/gsc.json", {"error": "Permission denied for property 'sc-domain:err.example'"})
            _write_json(repo / "reports/archive/2026-12-16/inspection.json", {"total": 1, "summary": {"pass": 0, "fail": 0, "neutral": 0, "error": 1}})
            reg = t / "sites.json"
            _write_json(reg, {"sites": {"err.example": {"repo": str(repo), "ga4_property_id": "333"}}})

            data = pdash.build_portfolio_data(reg, claude_seo_path=None, revenue_path=None, no_network=True, today=date(2026, 12, 17))
            html_out = pdash.render_html(data, "cmd")
            self.assertIn("拉取失败", html_out)
            self.assertIn("报错 1", html_out)
            self.assertNotIn("全部通过", html_out)
            self.assertEqual(data["sites"][0]["p1_count"], 1)

    def test_cli_outputs_html_and_markdown_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            out_html = t / "portfolio.html"
            example = ROOT / "sites.example.json"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/portfolio_dashboard.py"), "--sites-config", str(example), "--claude-seo-config", "", "--revenue-file", "", "--no-network", "--today", "2026-12-17", "--out", str(out_html)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_html.is_file())
            self.assertIn("站群总览", out_html.read_text(encoding="utf-8"))

            md_proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts/portfolio_dashboard.py"), "--sites-config", str(example), "--claude-seo-config", "", "--revenue-file", "", "--no-network", "--today", "2026-12-17", "--format", "markdown"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(md_proc.returncode, 0, md_proc.stderr)
            self.assertIn("# 站群总览 (2026-12-17)", md_proc.stdout)

    def test_revenue_example_template_valid(self):
        ledger = pdash.load_revenue_ledger(ROOT / "revenue.example.json")
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(ledger["period"], "2026-12")
        self.assertEqual(ledger["currency"], "USD")


if __name__ == "__main__":
    unittest.main()
