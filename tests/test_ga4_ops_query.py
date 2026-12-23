#!/usr/bin/env python3
"""Unit tests for scripts/ga4_ops_query.py."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import ga4_ops_query as mod


class TestGA4OpsQuery(unittest.TestCase):
    def test_date_windows(self):
        w = mod.compute_date_windows(7, today=date(2026, 12, 9))
        self.assertEqual(w["start"], "2026-12-02")
        self.assertEqual(w["end"], "2026-12-08")
        self.assertEqual(w["prev_start"], "2026-11-25")
        self.assertEqual(w["prev_end"], "2026-12-01")

    def test_estimate_net_revenue(self):
        net = mod.estimate_net_revenue(9.99, 1)
        self.assertAlmostEqual(net, 9.4003, places=4)
        self.assertAlmostEqual(mod.estimate_net_revenue(16.63, 0), 16.63, places=4)
        self.assertEqual(mod.estimate_net_revenue(0.0, 0), 0.0)

    def test_parse_ga4_rows(self):
        resp = {
            "dimensionHeaders": [{"name": "deviceCategory"}],
            "metricHeaders": [
                {"name": "sessions", "type": "TYPE_INTEGER"},
                {"name": "engagementRate", "type": "TYPE_FLOAT"},
            ],
            "rows": [
                {"dimensionValues": [{"value": "mobile"}], "metricValues": [{"value": "4131"}, {"value": "0.625"}]},
                {"dimensionValues": [{"value": "desktop"}], "metricValues": [{"value": "2388"}, {"value": "0.41"}]},
            ],
        }
        rows = mod.parse_ga4_rows(resp)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["deviceCategory"], "mobile")
        self.assertEqual(rows[0]["sessions"], 4131)
        self.assertAlmostEqual(rows[0]["engagementRate"], 0.625)

    def test_resolve_property_id_from_sites_config(self):
        cfg = {
            "sites": {
                "notesforadvent.com": {
                    "ga4_property_id": "491112223",
                    "type": "gefeisites",
                    "funnel_steps": ["page_view", "calendar_create"],
                }
            }
        }
        pid, meta = mod.resolve_property_id(None, "https://www.notesforadvent.com/", cfg)
        self.assertEqual(pid, "491112223")
        self.assertEqual(meta["type"], "gefeisites")

    def test_load_sites_config_merges_claude_seo_google_api_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cs_path = Path(tmp) / "google-api.json"
            cs_path.write_text(json.dumps({
                "service_account_path": "/tmp/sa.json",
                "properties": {
                    "krillion-game.app": {"gsc": "sc-domain:krillion-game.app", "ga4": "properties/559728561"},
                    "cabinquiz.org": {"gsc": "sc-domain:cabinquiz.org", "ga4": "properties/553512774"},
                },
            }), encoding="utf-8")
            sites_path = Path(tmp) / "sites.json"
            sites_path.write_text(json.dumps({
                "sites": {
                    "krillion-game.app": {"goal_event": "dive_complete", "funnel_steps": ["page_view", "dive_start", "dive_complete"]},
                }
            }), encoding="utf-8")
            merged = mod.load_sites_config(str(sites_path), claude_seo_config_path=cs_path)
            pid, meta = mod.resolve_property_id(None, "krillion-game.app", merged)
            self.assertEqual(pid, "559728561")
            self.assertEqual(meta["goal_event"], "dive_complete")
            pid2, _ = mod.resolve_property_id(None, "cabinquiz.org", merged)
            self.assertEqual(pid2, "553512774")

    def test_funnel_dropoff_detection(self):
        res = mod.compute_funnel_metrics(
            ["page_view", "tool_start", "tool_complete", "purchase"],
            {"page_view": 1000, "tool_start": 400, "tool_complete": 320, "purchase": 16},
        )
        self.assertEqual(len(res["steps"]), 4)
        self.assertEqual(res["steps"][1]["step_conv_pct"], 40.0)
        self.assertEqual(res["steps"][3]["cum_conv_pct"], 1.6)
        self.assertEqual(res["biggest_dropoff"]["from"], "page_view")
        self.assertEqual(res["biggest_dropoff"]["to"], "tool_start")
        self.assertEqual(res["biggest_dropoff"]["drop_users"], 600)

    def test_aggregate_orders_gefeisites_format(self):
        payload = {
            "orders": [
                {"status": "paid", "amount": 999, "refunded": 0, "currency": "usd", "src": json.dumps({"x": {"paywall": "baseline"}})},
                {"status": "paid", "amount": 1999, "refunded": 0, "currency": "usd", "src": json.dumps({"x": {"paywall": "monthly_first"}})},
                {"status": "refunded", "amount": 999, "refunded": 999, "currency": "usd", "src": json.dumps({"x": {"paywall": "baseline"}})},
            ]
        }
        agg = mod.aggregate_orders_by_variant(payload, "paywall")
        self.assertEqual(agg["baseline"]["orders"], 1)
        self.assertAlmostEqual(agg["baseline"]["after_refund_revenue"], 9.99, places=2)
        self.assertEqual(agg["monthly_first"]["orders"], 1)
        self.assertAlmostEqual(agg["monthly_first"]["net_revenue"], mod.estimate_net_revenue(19.99, 1), places=3)

    def test_experiment_sample_gate_and_winner(self):
        res_small = mod.evaluate_experiment_variants(
            exposures_by_variant={"baseline": 80, "arm_a": 90},
            goal_by_variant={"baseline": 10, "arm_a": 25},
            revenue_by_variant={},
            metric="conversion",
            min_exposures=150,
        )
        self.assertEqual(res_small["status"], "COLLECTING")

        res_win = mod.evaluate_experiment_variants(
            exposures_by_variant={"baseline": 400, "arm_a": 400},
            goal_by_variant={"baseline": 40, "arm_a": 80},
            revenue_by_variant={},
            metric="conversion",
            min_exposures=150,
        )
        self.assertEqual(res_win["status"], "WINNER_CANDIDATE")
        arm_a = next(v for v in res_win["variants"] if v["variant"] == "arm_a")
        self.assertLess(arm_a["p_value"], 0.01)

    def test_credential_auto_discovery_skips_non_sa_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "client_secret_123.json").write_text(json.dumps({"installed": {"client_id": "abc"}}), encoding="utf-8")
            (d / "my-gcp-project-abcd1234.json").write_text(
                json.dumps({"type": "service_account", "client_email": "sa@proj.iam.gserviceaccount.com"}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"GOOGLE_SERVICE_ACCOUNT_JSON": "", "GOOGLE_APPLICATION_CREDENTIALS": ""}, clear=False):
                info, source = mod.load_credential_info(None, search_dirs=[d])
                self.assertEqual(info["type"], "service_account")
                self.assertTrue(source.endswith("my-gcp-project-abcd1234.json"))

    def test_markdown_render_daily_brief_and_promo(self):
        class FakeClient:
            def run_report(self, pid, body):
                dims = [d["name"] for d in body.get("dimensions", [])]
                if not dims:
                    return {
                        "dimensionHeaders": [{"name": "dateRange"}],
                        "metricHeaders": [
                            {"name": "sessions", "type": "TYPE_INTEGER"},
                            {"name": "totalUsers", "type": "TYPE_INTEGER"},
                            {"name": "engagedSessions", "type": "TYPE_INTEGER"},
                            {"name": "engagementRate", "type": "TYPE_FLOAT"},
                            {"name": "screenPageViews", "type": "TYPE_INTEGER"},
                            {"name": "eventCount", "type": "TYPE_INTEGER"},
                            {"name": "ecommercePurchases", "type": "TYPE_INTEGER"},
                            {"name": "totalRevenue", "type": "TYPE_FLOAT"},
                        ],
                        "rows": [
                            {"dimensionValues": [{"value": "date_range_0"}], "metricValues": [{"value": "500"}, {"value": "420"}, {"value": "300"}, {"value": "0.60"}, {"value": "900"}, {"value": "3000"}, {"value": "0"}, {"value": "16.63"}]},
                            {"dimensionValues": [{"value": "date_range_1"}], "metricValues": [{"value": "400"}, {"value": "350"}, {"value": "220"}, {"value": "0.55"}, {"value": "700"}, {"value": "2400"}, {"value": "0"}, {"value": "15.22"}]},
                        ],
                    }
                if dims == ["sessionSource", "landingPagePlusQueryString"]:
                    return {
                        "dimensionHeaders": [{"name": "sessionSource"}, {"name": "landingPagePlusQueryString"}],
                        "metricHeaders": [
                            {"name": "sessions", "type": "TYPE_INTEGER"},
                            {"name": "totalUsers", "type": "TYPE_INTEGER"},
                            {"name": "engagedSessions", "type": "TYPE_INTEGER"},
                            {"name": "engagementRate", "type": "TYPE_FLOAT"},
                            {"name": "ecommercePurchases", "type": "TYPE_INTEGER"},
                            {"name": "totalRevenue", "type": "TYPE_FLOAT"},
                        ],
                        "rows": [
                            {"dimensionValues": [{"value": "chatgpt.com"}, {"value": "/"}], "metricValues": [{"value": "42"}, {"value": "38"}, {"value": "31"}, {"value": "0.738"}, {"value": "0"}, {"value": "0"}]},
                        ],
                    }
                if dims == ["eventName"]:
                    return {
                        "dimensionHeaders": [{"name": "eventName"}],
                        "metricHeaders": [{"name": "totalUsers", "type": "TYPE_INTEGER"}, {"name": "eventCount", "type": "TYPE_INTEGER"}],
                        "rows": [
                            {"dimensionValues": [{"value": "page_view"}], "metricValues": [{"value": "420"}, {"value": "900"}]},
                            {"dimensionValues": [{"value": "dive_start"}], "metricValues": [{"value": "280"}, {"value": "400"}]},
                            {"dimensionValues": [{"value": "promo_impression"}], "metricValues": [{"value": "300"}, {"value": "500"}]},
                            {"dimensionValues": [{"value": "promo_click"}], "metricValues": [{"value": "6"}, {"value": "6"}]},
                        ],
                    }
                return {"dimensionHeaders": [{"name": d} for d in dims], "metricHeaders": [], "rows": []}

        brief = mod.report_daily_brief(
            FakeClient(),
            "123456789",
            7,
            steps=["page_view", "dive_start"],
            promo_steps=["promo_impression", "promo_click"],
        )
        md = mod.render_markdown(brief, "krillion-game.app")
        self.assertIn("GA4 总览", md)
        self.assertIn("chatgpt.com", md)
        self.assertIn("站内互推", md)
        self.assertEqual(brief["overview"]["summary"]["estNetRevenue"]["current"], 16.63)

    def test_report_ad_monetization_with_and_without_data(self):
        class EmptyAdClient:
            def run_report(self, pid, body):
                return {"dimensionHeaders": [], "metricHeaders": [], "rows": []}

        empty = mod.report_ad_monetization(EmptyAdClient(), "123456789", 7)
        self.assertFalse(empty["has_ad_data"])
        self.assertIn("无 AdSense 展示或广告收入数据", mod.render_markdown(empty, "example.com"))

        class AdClient:
            def run_report(self, pid, body):
                dims = [d["name"] for d in body.get("dimensions", [])]
                mets = [m["name"] for m in body.get("metrics", [])]
                def make_row(dv, mv):
                    return {
                        "dimensionValues": [{"value": str(x)} for x in dv],
                        "metricValues": [{"value": str(x)} for x in mv],
                    }
                hdrs = [{"name": m, "type": "TYPE_FLOAT" if "Revenue" in m else "TYPE_INTEGER"} for m in mets]
                dim_hdrs = [{"name": d} for d in dims]
                if not dims:
                    return {"dimensionHeaders": [], "metricHeaders": hdrs, "rows": [make_row([], [1000, 600, 2000, 1500, 10, 10.0])]}
                if dims == ["adFormat"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["ANCHOR"], [400, 5, 6.0]),
                        make_row(["ON_PAGE"], [1100, 5, 4.0]),
                    ]}
                if dims == ["adUnitName"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["below-game-horiz"], [800, 1, 1.0]),
                        make_row(["(not set)"], [700, 9, 9.0]),
                    ]}
                if dims == ["adUnitName", "deviceCategory"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["(not set)", "mobile"], [400, 5, 6.0]),
                    ]}
                if dims == ["country"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["United States"], [700, 400, 1400, 900, 6, 7.0]),
                    ]}
                if dims == ["operatingSystem"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["Chrome OS"], [250, 120, 0, 0.3]),
                        make_row(["iOS"], [450, 780, 6, 6.7]),
                    ]}
                if dims == ["deviceCategory"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["desktop"], [600, 350, 1200, 800, 2, 3.0][:len(mets)]),
                    ]}
                if dims == ["sessionDefaultChannelGroup"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["Organic Search"], [700, 400, 1400, 1000, 6, 7.0]),
                    ]}
                if dims == ["landingPage"]:
                    return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": [
                        make_row(["/archive"], [200, 150, 600, 500, 4, 4.0]),
                    ]}
                return {"dimensionHeaders": dim_hdrs, "metricHeaders": hdrs, "rows": []}

        res = mod.report_ad_monetization(AdClient(), "123456789", 7)
        self.assertTrue(res["has_ad_data"])
        self.assertAlmostEqual(res["summary"]["ecpm"], 6.67, places=2)
        self.assertAlmostEqual(res["summary"]["session_rpm"], 10.0, places=2)
        self.assertEqual(res["by_unit"][0]["adUnitName"], "below-game-horiz")
        self.assertAlmostEqual(res["by_unit"][0]["imp_share_pct"], 53.3, places=1)
        self.assertEqual(res["top_country_detail"]["country"], "United States")
        self.assertEqual(res["top_country_detail"]["by_os"][0]["operatingSystem"], "Chrome OS")
        md = mod.render_markdown(res, "example.com")
        self.assertIn("AdSense 变现诊断", md)
        self.assertIn("below-game-horiz", md)
        self.assertIn("Chrome OS", md)
        self.assertIn("Session RPM", md)


if __name__ == "__main__":
    unittest.main()
