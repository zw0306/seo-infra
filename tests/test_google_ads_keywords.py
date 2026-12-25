#!/usr/bin/env python3
"""Unit tests for google_ads_keywords.py (cache, rate-limit, ideas, metrics, enrich-gsc, Gate 6 draft)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import google_ads_keywords as gak  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str, headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body) if isinstance(body, dict) else str(body)

    def json(self):
        return self._body if isinstance(self._body, dict) else json.loads(self._body)


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return self.responses.pop(0)


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(round(sec, 3))
        self.now += sec


class TestGoogleAdsKeywords(unittest.TestCase):
    def test_geo_and_lang_resolution(self):
        self.assertEqual(gak.resolve_geo_constants("US,gb,2124"), [
            "geoTargetConstants/2840",
            "geoTargetConstants/2826",
            "geoTargetConstants/2124",
        ])
        self.assertEqual(gak.resolve_geo_constants("ALL"), [])
        self.assertEqual(gak.resolve_lang_constant("en"), "languageConstants/1000")
        self.assertEqual(gak.resolve_lang_constant("zh-CN"), "languageConstants/1017")
        self.assertEqual(gak.resolve_lang_constant("ar"), "languageConstants/1019")
        self.assertEqual(gak.resolve_lang_constant("tw"), "languageConstants/1018")
        self.assertEqual(gak.resolve_lang_constant("pt-BR"), "languageConstants/1014")
        self.assertEqual(gak.detect_locale_from_url("https://example.com/es/unblur-image"), "es")
        self.assertEqual(gak.detect_locale_from_url("https://example.com/ar"), "ar")
        self.assertEqual(gak.detect_locale_from_url("https://example.com/tw/tool"), "zh-TW")
        self.assertEqual(gak.detect_locale_from_url("https://example.com/unblur-image", fallback="en"), "en")
        self.assertIsNone(gak.resolve_lang_constant("ALL"))
        with self.assertRaises(gak.AdsKeywordError):
            gak.resolve_geo_constants("ZZZ")
        with self.assertRaises(gak.AdsKeywordError):
            gak.resolve_lang_constant("klingon")

    def test_normalize_metric_trends_and_precision(self):
        raw = {
            "avgMonthlySearches": "14800",
            "competition": "HIGH",
            "competitionIndex": "85",
            "lowTopOfPageBidMicros": "610000",
            "highTopOfPageBidMicros": "6350000",
            "monthlySearchVolumes": [
                {"year": "2026", "month": "JUNE", "monthlySearches": "10000"},
                {"year": "2026", "month": "JULY", "monthlySearches": "10000"},
                {"year": "2026", "month": "AUGUST", "monthlySearches": "10000"},
                {"year": "2026", "month": "SEPTEMBER", "monthlySearches": "15000"},
                {"year": "2026", "month": "OCTOBER", "monthlySearches": "15000"},
                {"year": "2026", "month": "NOVEMBER", "monthlySearches": "15000"},
            ],
        }
        item = gak.normalize_keyword_metric("easy piano sheet music", raw)
        self.assertEqual(item["avgMonthlySearches"], 14800)
        self.assertEqual(item["competitionIndex"], 85)
        self.assertEqual(item["cpcLowUsd"], 0.61)
        self.assertEqual(item["cpcHighUsd"], 6.35)
        self.assertEqual(item["cpcMidUsd"], 3.48)
        self.assertEqual(item["latestMonth"], "2026-11")
        self.assertEqual(item["trend3mPct"], 50.0)
        self.assertEqual(item["precision"], "exact")

        bucketed = gak.normalize_keyword_metric(
            "test bucket",
            {"avgMonthlySearches": "5000", "monthlySearchVolumes": [{"year": "2026", "month": "NOVEMBER", "monthlySearches": "5000"}]},
        )
        self.assertEqual(bucketed["precision"], "bucketed")

    def test_rate_limiter_and_429_retry(self):
        clock = _FakeClock(start=100.0)
        sess = _FakeSession([
            _FakeResponse(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Rate limit"}}, headers={"Retry-After": "2"}),
            _FakeResponse(200, {"results": [{"text": "piano", "keywordMetrics": {"avgMonthlySearches": "33100"}}]}),
            _FakeResponse(200, {"results": [{"text": "guitar", "keywordMetrics": {"avgMonthlySearches": "22200"}}]}),
        ])
        client = gak.GoogleAdsKeywordClient(
            customer_id="123-456-7890",
            access_token="tok",
            min_interval_sec=1.1,
            retry_backoff=1.0,
            session=sess,
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
        )
        r1 = client.generate_historical_metrics(["piano"])
        r2 = client.generate_historical_metrics(["guitar"])
        self.assertEqual(r1[0]["avgMonthlySearches"], 33100)
        self.assertEqual(r2[0]["avgMonthlySearches"], 22200)
        # First call had 429 retry sleep (2.0s), second call had 1.1s throttle sleep
        self.assertIn(2.0, clock.sleeps)
        self.assertIn(1.1, clock.sleeps)
        # No developer-token sent by default
        self.assertNotIn("developer-token", sess.calls[0]["headers"])
        self.assertIn("/v26/customers/1234567890:generateKeywordHistoricalMetrics", sess.calls[0]["url"])

    def test_sqlite_cache_dedupes_metrics_and_handles_close_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = gak.KeywordCache(Path(tmp) / "cache.sqlite", ttl_days=30)
            sess = _FakeSession([
                _FakeResponse(200, {
                    "results": [
                        {
                            "text": "piano sheet music",
                            "closeVariants": ["piano sheet musics"],
                            "keywordMetrics": {"avgMonthlySearches": "33100", "competition": "HIGH", "competitionIndex": "90"},
                        }
                    ]
                }),
                _FakeResponse(200, {
                    "results": [
                        {
                            "text": "roblox piano sheets",
                            "keywordMetrics": {"avgMonthlySearches": "12100", "competition": "LOW", "competitionIndex": "15"},
                        }
                    ]
                }),
            ])
            client = gak.GoogleAdsKeywordClient(
                customer_id="1234567890", access_token="tok", min_interval_sec=0, session=sess
            )

            # Call 1: fetches piano sheet music (and caches its closeVariant too)
            res1 = gak.fetch_keyword_metrics(client, ["piano sheet musics"], cache=cache)
            self.assertEqual(res1["apiQueried"], 1)
            self.assertEqual(res1["cacheHits"], 0)
            self.assertEqual(res1["keywords"][0]["avgMonthlySearches"], 33100)

            # Call 2: piano sheet musics hits cache, only roblox piano sheets queries API!
            res2 = gak.fetch_keyword_metrics(
                client, ["piano sheet musics", "roblox piano sheets"], cache=cache
            )
            self.assertEqual(res2["cacheHits"], 1)
            self.assertEqual(res2["apiQueried"], 1)
            self.assertEqual(len(sess.calls), 2)
            self.assertEqual(sess.calls[1]["json"]["keywords"], ["roblox piano sheets"])

            st = cache.stats()
            self.assertGreaterEqual(st["metricsFresh"], 2)

    def test_ideas_warms_cache_and_emits_gate_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = gak.KeywordCache(Path(tmp) / "cache.sqlite", ttl_days=30)
            sess = _FakeSession([
                _FakeResponse(200, {
                    "results": [
                        {
                            "text": "morse code translator",
                            "keywordIdeaMetrics": {"avgMonthlySearches": "90500", "competition": "LOW", "competitionIndex": "12", "lowTopOfPageBidMicros": "250000", "highTopOfPageBidMicros": "1400000"},
                        },
                        {
                            "text": "morse code audio decoder",
                            "keywordIdeaMetrics": {"avgMonthlySearches": "14800", "competition": "LOW", "competitionIndex": "18", "lowTopOfPageBidMicros": "400000", "highTopOfPageBidMicros": "1900000"},
                        },
                        {
                            "text": "morse code chart pdf",
                            "keywordIdeaMetrics": {"avgMonthlySearches": "27100", "competition": "MEDIUM", "competitionIndex": "35"},
                        },
                    ]
                })
            ])
            client = gak.GoogleAdsKeywordClient(
                customer_id="1234567890", access_token="tok", min_interval_sec=0, session=sess
            )
            p1 = gak.fetch_keyword_ideas(client, seeds=["morse code"], limit=50, cache=cache)
            self.assertFalse(p1["cacheHit"])
            self.assertEqual(p1["totalIdeas"], 3)
            self.assertEqual(p1["keywords"][0]["keyword"], "morse code translator")

            # Second identical ideas call hits cache (0 extra HTTP calls)
            p2 = gak.fetch_keyword_ideas(client, seeds=["morse code"], limit=50, cache=cache)
            self.assertTrue(p2["cacheHit"])
            self.assertEqual(len(sess.calls), 1)

            # Metrics call for one of those keywords also hits warmed cache!
            m_res = gak.fetch_keyword_metrics(client, ["morse code audio decoder"], cache=cache)
            self.assertEqual(m_res["cacheHits"], 1)
            self.assertEqual(m_res["apiQueried"], 0)

            draft = gak.build_gate_keywords_draft(p1)
            self.assertEqual(draft["schema_version"], 1)
            self.assertEqual(draft["pages"]["/"]["primary"], "morse code")
            self.assertIn("/translator/", draft["pages"])

            md = gak.format_ideas_markdown(p1, max_comp=40)
            self.assertIn("Low-Competition Opportunities", md)
            self.assertIn("morse code translator", md)

    def test_enrich_gsc_opportunities_and_content_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            arch = root / "reports" / "archive" / "2026-12-18"
            arch.mkdir(parents=True)
            gsc_path = arch / "gsc.json"
            gsc_path.write_text(
                json.dumps({
                    "property": "sc-domain:example.com",
                    "date_range": {"start": "2026-12-09", "end": "2026-12-15"},
                    "rows": [
                        {"query": "top rank kw", "page": "https://example.com/", "clicks": 300, "impressions": 1000, "ctr": 30.0, "position": 1.8},
                        {"query": "striking kw a", "page": "https://example.com/a", "clicks": 40, "impressions": 800, "ctr": 5.0, "position": 6.2},
                        {"query": "striking kw b", "page": "https://example.com/b", "clicks": 10, "impressions": 600, "ctr": 1.67, "position": 13.5},
                        {"query": "tiny kw", "page": "https://example.com/c", "clicks": 0, "impressions": 5, "ctr": 0.0, "position": 9.0},
                    ],
                }),
                encoding="utf-8",
            )
            found = gak.find_latest_gsc_archive(root)
            self.assertEqual(found, gsc_path)

            sess = _FakeSession([
                # 1. Historical metrics for striking kw a & b
                _FakeResponse(200, {
                    "results": [
                        {"text": "striking kw a", "keywordMetrics": {"avgMonthlySearches": "5400", "competition": "LOW", "competitionIndex": "20", "lowTopOfPageBidMicros": "300000", "highTopOfPageBidMicros": "1100000"}},
                        {"text": "striking kw b", "keywordMetrics": {"avgMonthlySearches": "22200", "competition": "MEDIUM", "competitionIndex": "45", "lowTopOfPageBidMicros": "1000000", "highTopOfPageBidMicros": "3000000"}},
                    ]
                }),
                # 2. Ideas expansion for content gaps
                _FakeResponse(200, {
                    "results": [
                        {"text": "striking kw b", "keywordIdeaMetrics": {"avgMonthlySearches": "22200"}},
                        {"text": "brand new gap kw", "keywordIdeaMetrics": {"avgMonthlySearches": "9900", "competition": "LOW", "competitionIndex": "14"}},
                    ]
                }),
            ])
            client = gak.GoogleAdsKeywordClient(
                customer_id="1234567890", access_token="tok", min_interval_sec=0, session=sess
            )
            cache = gak.KeywordCache(root / "cache.sqlite", ttl_days=30)
            res = gak.enrich_gsc_opportunities(
                client, gsc_path, min_pos=4.0, max_pos=20.0, min_impressions=20, top_n=10, expand_top=1, cache=cache
            )
            self.assertEqual(res["enrichedCount"], 2)
            # striking kw b has much higher monthly demand + higher CPC -> ranks #1
            self.assertEqual(res["opportunities"][0]["query"], "striking kw b")
            self.assertEqual(res["opportunities"][0]["recommendedAction"], "补强正文/内链冲首页")
            self.assertEqual(res["opportunities"][1]["recommendedAction"], "优化 Title/H1/FAQ 冲前 3")
            # Content gap filters out keywords already present in GSC
            self.assertEqual([g["keyword"] for g in res["contentGaps"]], ["brand new gap kw"])

            md = gak.format_enrich_gsc_markdown(res)
            self.assertIn("GSC × Google Ads SEO Opportunity Brief", md)
            self.assertIn("brand new gap kw", md)

    def test_enrich_gsc_auto_lang_groups_by_url_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gsc_path = root / "gsc.json"
            gsc_path.write_text(
                json.dumps({
                    "property": "sc-domain:example.com",
                    "date_range": {"start": "2026-12-09", "end": "2026-12-15"},
                    "rows": [
                        {"query": "unblur photo", "page": "https://example.com/unblur-image", "clicks": 10, "impressions": 200, "ctr": 5.0, "position": 8.0},
                        {"query": "mejorar calidad imagen", "page": "https://example.com/es", "clicks": 20, "impressions": 300, "ctr": 6.7, "position": 9.5},
                        {"query": "تحسين جودة الصور", "page": "https://example.com/ar", "clicks": 5, "impressions": 150, "ctr": 3.3, "position": 14.0},
                    ],
                }),
                encoding="utf-8",
            )
            sess = _FakeSession([
                # Group 1: es (highest impressions first)
                _FakeResponse(200, {"results": [{"text": "mejorar calidad imagen", "keywordMetrics": {"avgMonthlySearches": "110000"}}]}),
                # Group 2: en
                _FakeResponse(200, {"results": [{"text": "unblur photo", "keywordMetrics": {"avgMonthlySearches": "49500"}}]}),
                # Group 3: ar
                _FakeResponse(200, {"results": [{"text": "تحسين جودة الصور", "keywordMetrics": {"avgMonthlySearches": "74000"}}]}),
                # Ideas expansion for es, ar, en
                _FakeResponse(200, {"results": [{"text": "mejorar fotos gratis", "keywordIdeaMetrics": {"avgMonthlySearches": "60500"}}]}),
                _FakeResponse(200, {"results": [{"text": "توضيح الصور بالذكاء الاصطناعي", "keywordIdeaMetrics": {"avgMonthlySearches": "40500"}}]}),
                _FakeResponse(200, {"results": [{"text": "unblur image online", "keywordIdeaMetrics": {"avgMonthlySearches": "33100"}}]}),
            ])
            client = gak.GoogleAdsKeywordClient(
                customer_id="1234567890", access_token="tok", min_interval_sec=0, session=sess
            )
            cache = gak.KeywordCache(root / "cache.sqlite", ttl_days=30)
            res = gak.enrich_gsc_opportunities(
                client, gsc_path, min_pos=4.0, max_pos=20.0, min_impressions=20, top_n=10,
                expand_top=1, geo="ALL", lang="en", auto_lang=True, cache=cache,
            )
            self.assertTrue(res["autoLang"])
            self.assertEqual(res["geo"], "ALL")
            # Verify no geoTargetConstants sent when geo=ALL and distinct languageConstants per group
            metrics_langs = [c["json"]["language"] for c in sess.calls[:3]]
            self.assertEqual(metrics_langs, ["languageConstants/1003", "languageConstants/1000", "languageConstants/1019"])
            for c in sess.calls:
                self.assertNotIn("geoTargetConstants", c["json"])
            by_q = {r["query"]: r for r in res["opportunities"]}
            self.assertEqual(by_q["mejorar calidad imagen"]["queryLang"], "es")
            self.assertEqual(by_q["mejorar calidad imagen"]["avgMonthlySearches"], 110000)
            self.assertEqual(by_q["تحسين جودة الصور"]["queryLang"], "ar")
            self.assertEqual(len(res["contentGaps"]), 3)
            md = gak.format_enrich_gsc_markdown(res)
            self.assertIn("ALL/auto(", md)
            self.assertIn("| Lang |", md)

    def test_config_resolution_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "google-ads.json"
            tok_file = Path(tmp) / "token_ads.json"
            tok_file.write_text("{}", encoding="utf-8")
            cfg_file.write_text(
                json.dumps({
                    "customer_id": "111-222-3333",
                    "login_customer_id": "999-888-7777",
                    "token_file": "token_ads.json",
                    "default_geo": "GB",
                }),
                encoding="utf-8",
            )
            resolved = gak.resolve_ads_config(config_path=cfg_file)
            self.assertEqual(resolved["customer_id"], "1112223333")
            self.assertEqual(resolved["login_customer_id"], "9998887777")
            self.assertEqual(resolved["token_file"], tok_file)
            self.assertEqual(resolved["default_geo"], "GB")
            self.assertEqual(resolved["developer_token"], "")


if __name__ == "__main__":
    unittest.main()
