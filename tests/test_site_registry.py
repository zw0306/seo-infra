#!/usr/bin/env python3
"""Unit tests for scripts/site_registry.py (uses temporary directories only)."""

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
import site_registry as sr  # noqa: E402


def _make_repo(base: Path, name: str, *, workflows: list[str] | None = None, ops_log: str | None = None, archive_date: str | None = None, clarity: bool = False) -> Path:
    repo = base / name
    repo.mkdir(parents=True, exist_ok=True)
    if workflows:
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        for wf in workflows:
            (wf_dir / wf).write_text("name: test\n", encoding="utf-8")
    if ops_log is not None:
        p = repo / ops_log
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# Log\n", encoding="utf-8")
    if archive_date:
        (repo / "reports" / "archive" / archive_date).mkdir(parents=True, exist_ok=True)
    if clarity:
        (repo / "scripts").mkdir(parents=True, exist_ok=True)
        (repo / "scripts" / "clarity-analyzer.mjs").write_text("// ok\n", encoding="utf-8")
    return repo


def _make_backlinks_db(path: Path, rows: list[tuple[str, int]]) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, domain TEXT, is_active INTEGER)")
    con.executemany("INSERT INTO projects (domain, is_active) VALUES (?, ?)", rows)
    con.commit()
    con.close()
    return path


class TestSiteRegistry(unittest.TestCase):
    def test_clean_active_and_paused_sites_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repos = t / "repos"
            game = _make_repo(
                repos,
                "ex-game",
                workflows=["seo-weekly-report.yml", "seo-monitor.yml"],
                ops_log="reports/ops-log.md",
                archive_date="2026-12-11",
                clarity=True,
            )
            (game / "reports" / "ops-log.md").write_text(
                "| `2026-12-01` | x | y | ⏳ 待复盘 (2026-12-15) |\n",
                encoding="utf-8",
            )
            reg = t / "sites.json"
            reg.write_text(json.dumps({
                "sites": {
                    "example-game.app": {
                        "repo": str(game),
                        "archetype": "free-game-adsense",
                        "stack": "astro-cf",
                        "clarity_script": "scripts/clarity-analyzer.mjs",
                    },
                    "example-old.com": {
                        "repo": str(repos / "missing-paused"),
                        "status": "paused",
                        "archetype": "paid-saas-subscription",
                    },
                }
            }), encoding="utf-8")
            cs = t / "google-api.json"
            cs.write_text(json.dumps({
                "api_key": "DO-NOT-PRINT-THIS",
                "properties": {
                    "example-game.app": {"gsc": "sc-domain:example-game.app", "ga4": "properties/123456"}
                }
            }), encoding="utf-8")
            bl = _make_backlinks_db(t / "backlinks.db", [("example-game.app", 1)])

            report = sr.audit_registry(
                reg,
                claude_seo_path=cs,
                backlinks_db_path=bl,
                repos_dir=repos,
                stale_days=10,
                today=date(2026, 12, 17),
            )
            self.assertEqual(report["summary"]["red"], 0)
            self.assertEqual(report["summary"]["yellow"], 0)
            self.assertEqual(report["summary"]["active"], 1)
            self.assertEqual(report["summary"]["inactive"], 1)
            active_row = next(r for r in report["sites"] if r["domain"] == "example-game.app")
            self.assertEqual(active_row["ga4_property_id"], "123456")
            self.assertEqual(active_row["monetization"], "ads")
            self.assertEqual(active_row["ops_due"], 1)
            self.assertTrue(active_row["in_backlinks"])
            md = sr.format_markdown_audit(report, include_backlinks=True)
            self.assertNotIn("DO-NOT-PRINT-THIS", md)

    def test_detects_missing_workflow_stale_archive_and_cross_source_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repos = t / "repos"
            site_a = _make_repo(repos, "site-a", workflows=["seo-weekly-report.yml"], archive_date="2026-11-01")
            _make_repo(repos, "unreg-site", workflows=["seo-weekly-report.yml"])
            _make_repo(repos, "seo-infra", workflows=["seo-report-core.yml"])

            reg = t / "sites.json"
            reg.write_text(json.dumps({
                "sites": {
                    "a.example": {"repo": str(site_a), "ga4_property_id": "999001"},
                    "b.example": {"repo": str(repos / "no-such-dir")},
                }
            }), encoding="utf-8")
            cs = t / "google-api.json"
            cs.write_text(json.dumps({
                "properties": {
                    "a.example": {"ga4": "properties/999001"},
                    "only-cs.example": {"ga4": "properties/999002"},
                }
            }), encoding="utf-8")
            bl = _make_backlinks_db(t / "backlinks.db", [("only-bl.example", 1), ("inactive-bl.example", 0)])
            legacy = t / "legacy.json"
            legacy.write_text(json.dumps({
                "bing_api_key": "SUPER-SECRET-KEY",
                "sites": [
                    {"name": "old", "domain": "only-legacy.example", "ga4_property_id": "111", "clarity_api_token": "TOK"},
                    {"name": "a", "domain": "a.example", "ga4_property_id": ""},
                ]
            }), encoding="utf-8")

            report = sr.audit_registry(
                reg,
                claude_seo_path=cs,
                backlinks_db_path=bl,
                repos_dir=repos,
                seo_project_config_path=legacy,
                stale_days=10,
                today=date(2026, 12, 17),
            )
            codes = {(f["severity"], f["code"], f["site"]) for f in report["findings"]}
            self.assertIn(("YELLOW", "missing_workflow", "a.example"), codes)
            self.assertIn(("YELLOW", "missing_ops_log", "a.example"), codes)
            self.assertIn(("YELLOW", "stale_archive", "a.example"), codes)
            self.assertIn(("RED", "missing_repo_dir", "b.example"), codes)
            self.assertIn(("RED", "missing_ga4_mapping", "b.example"), codes)
            self.assertIn(("YELLOW", "unregistered_claude_seo_site", "only-cs.example"), codes)
            self.assertIn(("YELLOW", "unregistered_backlink_project", "only-bl.example"), codes)
            self.assertNotIn(("YELLOW", "unregistered_backlink_project", "inactive-bl.example"), codes)
            self.assertIn(("YELLOW", "unregistered_repo_with_seo", "unreg-site"), codes)
            self.assertIn(("INFO", "legacy_seo_project_only", "only-legacy.example"), codes)
            self.assertIn(("INFO", "legacy_ga4_drift", "a.example"), codes)
            dumped = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("SUPER-SECRET-KEY", dumped)
            self.assertNotIn("TOK", dumped)

    def test_detects_secret_key_duplicate_repo_and_strict_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            shared = _make_repo(t, "shared", workflows=["seo-weekly-report.yml", "seo-monitor.yml"], ops_log="reports/ops-log.md", archive_date="2026-12-16")
            reg = t / "sites.json"
            reg.write_text(json.dumps({
                "service_account_file": "/tmp/sa.json",
                "sites": {
                    "one.example": {"repo": str(shared), "ga4_property_id": "123", "api_key": "oops"},
                    "two.example": {"repo": str(shared), "ga4_property_id": "abc", "status": "bogus"},
                }
            }), encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "site_registry.py"), "audit", "--sites-config", str(reg), "--claude-seo-config", "", "--today", "2026-12-17", "--format", "json", "--strict"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            codes = {f["code"] for f in data["findings"]}
            self.assertIn("secret_key_in_registry", codes)
            self.assertIn("invalid_ga4_id", codes)
            self.assertIn("invalid_status", codes)
            self.assertIn("duplicate_repo", codes)
            # service_account_file at top level is allowed
            secret_msgs = [f["message"] for f in data["findings"] if f["code"] == "secret_key_in_registry"]
            self.assertEqual(len(secret_msgs), 1)
            self.assertIn("sites.one.example.api_key", secret_msgs[0])

    def test_list_subcommand_and_example_template_valid(self):
        example = ROOT / "sites.example.json"
        self.assertTrue(example.is_file())
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "site_registry.py"), "list", "--sites-config", str(example), "--claude-seo-config", "", "--format", "json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(len(data["sites"]), 5)
        self.assertTrue(all(s["domain"].startswith("example-") for s in data["sites"]))

        md_proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "site_registry.py"), "list", "--sites-config", str(example), "--claude-seo-config", ""],
            capture_output=True,
            text=True,
        )
        self.assertEqual(md_proc.returncode, 0, md_proc.stderr)
        self.assertIn("`example-game.app`", md_proc.stdout)

    def test_ignore_list_suppresses_drift_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repos = t / "repos"
            site_a = _make_repo(repos, "site-a", workflows=["seo-weekly-report.yml", "seo-monitor.yml"], ops_log="reports/ops-log.md", archive_date="2026-12-16")
            _make_repo(repos, "ignored-repo", workflows=["seo-weekly-report.yml"])
            _make_repo(repos, "keep-alert-repo", workflows=["seo-weekly-report.yml"])
            reg = t / "sites.json"
            reg.write_text(json.dumps({
                "ignore": {
                    "domains": ["ignored.example", "https://www.Legacy-Skip.example/"],
                    "repos": ["ignored-repo"],
                },
                "sites": {
                    "a.example": {"repo": str(site_a), "ga4_property_id": "1001"},
                },
            }), encoding="utf-8")
            cs = t / "google-api.json"
            cs.write_text(json.dumps({"properties": {"a.example": {"ga4": "1001"}, "ignored.example": {"ga4": "1002"}, "alert.example": {"ga4": "1003"}}}), encoding="utf-8")
            bl = _make_backlinks_db(t / "backlinks.db", [("ignored.example", 1)])
            legacy = t / "legacy.json"
            legacy.write_text(json.dumps({"sites": [{"domain": "legacy-skip.example"}, {"domain": "legacy-keep.example"}]}), encoding="utf-8")

            report = sr.audit_registry(reg, claude_seo_path=cs, backlinks_db_path=bl, repos_dir=repos, seo_project_config_path=legacy, today=date(2026, 12, 17))
            codes = {(f["code"], f["site"]) for f in report["findings"]}
            self.assertNotIn(("unregistered_claude_seo_site", "ignored.example"), codes)
            self.assertNotIn(("unregistered_backlink_project", "ignored.example"), codes)
            self.assertNotIn(("unregistered_repo_with_seo", "ignored-repo"), codes)
            self.assertNotIn(("legacy_seo_project_only", "legacy-skip.example"), codes)
            self.assertIn(("unregistered_claude_seo_site", "alert.example"), codes)
            self.assertIn(("unregistered_repo_with_seo", "keep-alert-repo"), codes)
            self.assertIn(("legacy_seo_project_only", "legacy-keep.example"), codes)
            self.assertEqual(report["summary"]["ignored_domains"], 2)
            self.assertEqual(report["summary"]["ignored_repos"], 1)

    def test_missing_registry_returns_exit_2(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "site_registry.py"), "audit", "--sites-config", "/nonexistent/sites.json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
