#!/usr/bin/env python3
"""Unit tests for google_weekly_fetch.py and GSC Generative AI report integrations."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import generate_weekly_markdown as md_gen  # noqa: E402
import google_weekly_fetch as gwf  # noqa: E402
import portfolio_dashboard as pdash  # noqa: E402
import seo_weekly_summary as summary  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str, headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body) if isinstance(body, dict) else str(body)

    def json(self):
        if isinstance(self._body, dict):
            return self._body
        return json.loads(self._body)


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, json=None, params=None, headers=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "json": json, "params": params, "headers": headers})
        return self.responses.pop(0)

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "params": params, "headers": headers})
        return self.responses.pop(0)


class TestGoogleWeeklyFetch(unittest.TestCase):
    def test_scope_and_search_type_validation(self):
        dims, st, sc = gwf.validate_gsc_query_args(["page"], "webMultimodal", "GENERATIVE_AI")
        self.assertEqual((dims, st, sc), (["page"], "webMultimodal", "generativeAi"))

        dims2, st2, sc2 = gwf.validate_gsc_query_args([], "WEB", "generativeAi")
        self.assertEqual((dims2, st2, sc2), ([], "web", "generativeAi"))

        with self.assertRaises(ValueError):
            gwf.validate_gsc_query_args(["query"], "web", "generativeAi")
        with self.assertRaises(ValueError):
            gwf.validate_gsc_query_args(["page"], "image", "generativeAi")
        with self.assertRaises(ValueError):
            gwf.validate_gsc_query_args(["page"], "web", "invalid_scope")

    def test_retry_on_429_and_503(self):
        sleeps: list[float] = []
        sess = _FakeSession([
            _FakeResponse(429, {"error": {"message": "Rate limit"}}, headers={"Retry-After": "1"}),
            _FakeResponse(503, {"error": {"message": "Backend error"}}),
            _FakeResponse(200, {"rows": [{"clicks": 10, "impressions": 100, "ctr": 0.1, "position": 4.2}]}),
        ])
        client = gwf.GoogleRestClient(access_token="tok", session=sess, sleep_fn=sleeps.append, retry_backoff=0.5)
        res = client.request_json("POST", "https://example.test/api", payload={"a": 1})
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(len(sleeps), 2)

    def test_gsc_query_pagination_and_dimensionless_totals(self):
        # First call returns 2 rows (under page size -> 1 page), second call is dimensionless totals
        sess = _FakeSession([
            _FakeResponse(200, {
                "rows": [
                    {"keys": ["alpha", "https://example.com/a"], "clicks": 30, "impressions": 200, "ctr": 0.15, "position": 5.2},
                    {"keys": ["beta", "https://example.com/b"], "clicks": 10, "impressions": 80, "ctr": 0.125, "position": 2.1},
                ]
            }),
            _FakeResponse(200, {
                "rows": [{"clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 6.4}]
            }),
        ])
        client = gwf.GoogleRestClient(access_token="tok", session=sess)
        out = gwf.fetch_gsc_query(client, "sc-domain:example.com", "2026-12-14", "2026-12-20")
        self.assertIsNone(out["error"])
        self.assertEqual(out["totals"], {"clicks": 100, "impressions": 1000, "ctr": 10.0, "position": 6.4})
        self.assertEqual(out["totals_source"], "dimensionless_aggregate")
        self.assertEqual(out["row_count"], 2)
        self.assertEqual(out["rows"][0]["query"], "alpha")
        self.assertEqual(out["rows"][0]["ctr"], 15.0)
        # alpha is position 5.2 with 200 impressions -> qualifies as quick win
        self.assertEqual(len(out["quick_wins"]), 1)
        self.assertEqual(out["quick_wins"][0]["keys"][0], "alpha")

    def test_gsc_ai_report_web_and_web_multimodal(self):
        sess = _FakeSession([
            # web this week totals
            _FakeResponse(200, {"rows": [{"clicks": 200, "impressions": 4000, "ctr": 0.05}]}),
            # web prev week totals
            _FakeResponse(200, {"rows": [{"clicks": 160, "impressions": 3200, "ctr": 0.05}]}),
            # web devices
            _FakeResponse(200, {"rows": [
                {"keys": ["DESKTOP"], "clicks": 140, "impressions": 2800, "ctr": 0.05},
                {"keys": ["MOBILE"], "clicks": 60, "impressions": 1200, "ctr": 0.05},
            ]}),
            # web top pages this week
            _FakeResponse(200, {"rows": [
                {"keys": ["https://example.com/"], "clicks": 120, "impressions": 2000, "ctr": 0.06},
                {"keys": ["https://example.com/tool"], "clicks": 80, "impressions": 2000, "ctr": 0.04},
            ]}),
            # web top pages prev week
            _FakeResponse(200, {"rows": [
                {"keys": ["https://example.com/"], "clicks": 100, "impressions": 1800, "ctr": 0.055},
            ]}),
            # web daily
            _FakeResponse(200, {"rows": [{"keys": ["2026-12-14"], "clicks": 30, "impressions": 600, "ctr": 0.05}]}),
            # webMultimodal this week totals
            _FakeResponse(200, {"rows": [{"clicks": 15, "impressions": 300, "ctr": 0.05}]}),
            # webMultimodal prev week totals
            _FakeResponse(200, {"rows": [{"clicks": 10, "impressions": 250, "ctr": 0.04}]}),
            # webMultimodal top pages
            _FakeResponse(200, {"rows": [{"keys": ["https://example.com/tool"], "clicks": 12, "impressions": 220, "ctr": 0.0545}]}),
        ])
        client = gwf.GoogleRestClient(access_token="tok", session=sess)
        report = gwf.fetch_gsc_ai_report(
            client=client,
            site_url="sc-domain:example.com",
            start_date="2026-12-14",
            end_date="2026-12-20",
            overall_this={"clicks": 1000, "impressions": 20000, "ctr": 5.0},
            overall_prev={"clicks": 800, "impressions": 16000, "ctr": 5.0},
        )
        self.assertIsNone(report["error"])
        self.assertTrue(report["included_in_overall"])
        self.assertEqual(report["prev_date_range"], {"start": "2026-12-07", "end": "2026-12-13"})
        self.assertEqual(report["web"]["clicks"], 200)
        self.assertEqual(report["web"]["clicks_delta_pct"], 25.0)
        self.assertEqual(report["web"]["share_of_overall_clicks_pct"], 20.0)
        self.assertEqual(report["web"]["share_of_overall_impressions_pct"], 20.0)
        self.assertEqual(report["web"]["top_pages"][0]["clicks_diff"], 20)
        self.assertEqual(report["web"]["top_pages"][1]["prev_clicks"], 0)
        self.assertEqual(report["web_multimodal"]["clicks"], 15)
        self.assertEqual(report["web_multimodal"]["clicks_delta_pct"], 50.0)
        self.assertEqual(report["web_multimodal"]["top_pages"][0]["page"], "https://example.com/tool")
        # Confirm actual REST calls used scope=generativeAi and both web + webMultimodal
        scopes_sent = {c["json"].get("scope") for c in sess.calls}
        types_sent = {c["json"].get("type") for c in sess.calls}
        self.assertEqual(scopes_sent, {"generativeAi"})
        self.assertEqual(types_sent, {"web", "webMultimodal"})

    def test_gsc_inspect_batch(self):
        sess = _FakeSession([
            _FakeResponse(200, {
                "inspectionResult": {
                    "indexStatusResult": {
                        "verdict": "PASS",
                        "coverageState": "Submitted and indexed",
                        "robotsTxtState": "ALLOWED",
                        "indexingState": "INDEXING_ALLOWED",
                        "pageFetchState": "SUCCESSFUL",
                        "lastCrawlTime": "2026-12-20T01:00:00Z",
                        "googleCanonical": "https://example.com/",
                        "userCanonical": "https://example.com/",
                    }
                }
            }),
            _FakeResponse(200, {
                "inspectionResult": {
                    "indexStatusResult": {
                        "verdict": "NEUTRAL",
                        "coverageState": "Crawled - currently not indexed",
                    }
                }
            }),
        ])
        client = gwf.GoogleRestClient(access_token="tok", session=sess)
        out = gwf.fetch_gsc_inspect_batch(
            client,
            ["https://example.com/", "https://example.com/new"],
            "sc-domain:example.com",
            delay=0,
        )
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["summary"], {"pass": 1, "fail": 0, "neutral": 1, "error": 0})
        self.assertTrue(out["results"][0]["canonical"]["match"])

    def test_ga4_organic_rest_format(self):
        sess = _FakeSession([
            _FakeResponse(200, {
                "rows": [
                    {
                        "dimensionValues": [{"value": "20261219"}],
                        "metricValues": [
                            {"value": "100"}, {"value": "80"}, {"value": "240"},
                            {"value": "0.35"}, {"value": "120.4"}, {"value": "0.65"},
                        ],
                    },
                    {
                        "dimensionValues": [{"value": "20261220"}],
                        "metricValues": [
                            {"value": "120"}, {"value": "95"}, {"value": "300"},
                            {"value": "0.30"}, {"value": "140.0"}, {"value": "0.70"},
                        ],
                    },
                ],
                "propertyQuota": {"tokensPerDay": {"consumed": 1, "remaining": 199999}},
            }),
            _FakeResponse(200, {
                "rows": [
                    {
                        "dimensionValues": [{"value": "/tool"}],
                        "metricValues": [
                            {"value": "150"}, {"value": "110"}, {"value": "360"},
                            {"value": "0.28"}, {"value": "0.72"},
                        ],
                    }
                ]
            }),
        ])
        client = gwf.GoogleRestClient(access_token="tok", session=sess)
        out = gwf.fetch_ga4_organic(client, "properties/123456", days=7, today=date(2026, 12, 21))
        self.assertIsNone(out["error"])
        self.assertEqual(out["totals"]["sessions"], 220)
        self.assertEqual(out["totals"]["avg_daily_sessions"], 110.0)
        self.assertEqual(out["daily_data"][0]["bounce_rate"], 35.0)
        self.assertEqual(out["top_pages"][0]["landing_page"], "/tool")
        self.assertEqual(out["top_pages"][0]["engagement_rate"], 72.0)

    def test_pagespeed_scores_and_key_header(self):
        sess = _FakeSession([
            _FakeResponse(200, {
                "lighthouseResult": {
                    "lighthouseVersion": "13.8.0",
                    "categories": {
                        "performance": {"score": 0.92},
                        "seo": {"score": 1.0},
                    },
                    "audits": {
                        "largest-contentful-paint": {"numericValue": 1450.0, "displayValue": "1.5 s", "score": 0.99},
                    },
                }
            })
        ])
        client = gwf.GoogleRestClient(access_token=None, session=sess)
        out = gwf.fetch_pagespeed(client, "https://example.com/", strategies=["mobile"], api_key="secret-k")
        self.assertIsNone(out["error"])
        self.assertEqual(out["performance_score"], 92)
        self.assertEqual(out["psi"]["mobile"]["lighthouse_scores"]["performance"], 92)
        self.assertEqual(sess.calls[0]["headers"]["x-goog-api-key"], "secret-k")


class TestGscAiReportRendering(unittest.TestCase):
    def _sample_gsc_ai(self) -> dict:
        return {
            "property": "sc-domain:example.com",
            "scope": "generativeAi",
            "included_in_overall": True,
            "date_range": {"start": "2026-12-14", "end": "2026-12-20"},
            "prev_date_range": {"start": "2026-12-07", "end": "2026-12-13"},
            "overall": {"clicks": 1000, "impressions": 20000, "ctr": 5.0, "prev_clicks": 900, "prev_impressions": 18000},
            "web": {
                "clicks": 200,
                "impressions": 5000,
                "ctr": 4.0,
                "prev_clicks": 160,
                "prev_impressions": 4000,
                "prev_ctr": 4.0,
                "clicks_delta_pct": 25.0,
                "impressions_delta_pct": 25.0,
                "share_of_overall_clicks_pct": 20.0,
                "share_of_overall_impressions_pct": 25.0,
                "by_device": [
                    {"device": "DESKTOP", "clicks": 140, "impressions": 3500, "ctr": 4.0},
                    {"device": "MOBILE", "clicks": 60, "impressions": 1500, "ctr": 4.0},
                ],
                "top_pages": [
                    {"page": "https://example.com/", "clicks": 120, "prev_clicks": 100, "clicks_diff": 20, "impressions": 3000, "ctr": 4.0},
                    {"page": "https://example.com/tool", "clicks": 80, "prev_clicks": 60, "clicks_diff": 20, "impressions": 2000, "ctr": 4.0},
                ],
            },
            "web_multimodal": {
                "clicks": 18,
                "impressions": 450,
                "ctr": 4.0,
                "prev_clicks": 12,
                "prev_impressions": 300,
                "prev_ctr": 4.0,
                "clicks_delta_pct": 50.0,
                "impressions_delta_pct": 50.0,
                "top_pages": [
                    {"page": "https://example.com/tool", "clicks": 15, "impressions": 350, "ctr": 4.29},
                ],
            },
            "error": None,
        }

    def test_telegram_summary_renders_web_and_multimodal(self):
        sec = summary.build_gsc_ai_section(self._sample_gsc_ai())
        self.assertIn("Google AI 搜索", sec)
        self.assertIn("已含在 GSC 总盘内", sec)
        self.assertIn("Web AI：200 点击（+25.0%，占总盘 20.0%）", sec)
        self.assertIn("多模态 AI (webMultimodal)：18 点击（+50.0%）｜450 曝光", sec)
        self.assertIn("`/tool` (80)", sec)
        self.assertIn("Top 多模态页", sec)

    def test_weekly_markdown_renders_gsc_ai_section(self):
        md = md_gen.render_gsc_ai_markdown(self._sample_gsc_ai(), section_num="9")
        self.assertIn("## 9. 🤖 Google AI 搜索表现（AI Overviews / AI Mode）", md)
        self.assertIn("Web AI (`type=web`)", md)
        self.assertIn("多模态 AI (`type=webMultimodal`)", md)
        self.assertIn("20.0% / 25.0%", md)
        self.assertIn("多模态 AI (`webMultimodal`) Top 5 落地页", md)

    def test_weekly_markdown_cli_with_gsc_ai_flag(self):
        script = ROOT / "scripts" / "generate_weekly_markdown.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gsc_payload = {
                "date_range": {"start": "2026-12-14", "end": "2026-12-20"},
                "totals": {"clicks": 1000, "impressions": 20000, "ctr": 5.0, "position": 5.0},
                "rows": [
                    {"query": "sample tool", "page": "https://example.com/", "clicks": 100, "impressions": 1000, "ctr": 10.0, "position": 5.0}
                ],
            }
            (root / "gsc.json").write_text(json.dumps(gsc_payload), encoding="utf-8")
            (root / "gsc_last.json").write_text(json.dumps(gsc_payload), encoding="utf-8")
            (root / "gsc-ai.json").write_text(json.dumps(self._sample_gsc_ai()), encoding="utf-8")
            out_md = root / "report.md"
            proc = subprocess.run(
                [
                    sys.executable, str(script),
                    "--gsc-this", str(root / "gsc.json"),
                    "--gsc-last", str(root / "gsc_last.json"),
                    "--gsc-ai", str(root / "gsc-ai.json"),
                    "--domain", "example.com",
                    "--out", str(out_md),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            text = out_md.read_text(encoding="utf-8")
            self.assertIn("Google AI 搜索表现", text)
            self.assertIn("webMultimodal", text)

    def test_portfolio_dashboard_includes_gsc_ai_and_multimodal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "site-a"
            arch = repo / "reports/archive/2026-12-18"
            arch.mkdir(parents=True)
            (arch / "gsc.json").write_text(
                json.dumps({"totals": {"clicks": 1000, "impressions": 20000, "ctr": 5.0, "position": 4.5}}),
                encoding="utf-8",
            )
            (arch / "gsc-ai.json").write_text(json.dumps(self._sample_gsc_ai()), encoding="utf-8")
            reg = root / "sites.json"
            reg.write_text(
                json.dumps({"sites": {"example.com": {"repo": str(repo), "status": "active", "monetization": "ads"}}}),
                encoding="utf-8",
            )
            data = pdash.build_portfolio_data(
                registry_path=reg,
                claude_seo_path=root / "none.json",
                no_network=True,
                today=date(2026, 12, 20),
            )
            self.assertTrue(data["has_gsc_ai"])
            self.assertEqual(data["totals"]["gsc_ai_clicks"], 200)
            self.assertEqual(data["totals"]["gsc_ai_mm_clicks"], 18)
            self.assertEqual(data["totals"]["gsc_ai_share_pct"], 20.0)
            html_out = pdash.render_html(data, "python3 scripts/portfolio_dashboard.py")
            self.assertIn("GSC AI (7d)", html_out)
            self.assertIn("多模态 18", html_out)
            md_out = pdash.format_markdown(data)
            self.assertIn("GSC AI (Web / 多模态)", md_out)
            self.assertIn("200 (20.0%) / MM:18", md_out)


if __name__ == "__main__":
    unittest.main()
