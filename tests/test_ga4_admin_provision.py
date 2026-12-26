#!/usr/bin/env python3
"""Unit tests for scripts/ga4_admin_provision.py (fully offline, mock REST client + temp dirs)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ga4_admin_provision as gap  # noqa: E402
import site_registry as sr  # noqa: E402


class FakeAdminClient:
    """In-memory mock of GA4AdminClient recording all write calls."""

    def __init__(self, *, accounts: list[dict] | None = None, properties: dict[str, dict] | None = None):
        self.accounts = accounts if accounts is not None else [
            {
                "account": "accounts/123456789",
                "displayName": "test-account",
                "propertySummaries": [],
            }
        ]
        # Map property_id -> state dict
        self.properties: dict[str, dict] = properties if properties is not None else {}
        self.writes: list[tuple[str, dict]] = []
        self._next_pid = 900000001
        self._next_sid = 700000001

    def list_account_summaries(self) -> list[dict]:
        summaries = []
        for acc in self.accounts:
            acc_copy = dict(acc)
            acc_res = acc_copy["account"]
            ps_list = list(acc_copy.get("propertySummaries") or [])
            known_pids = {p.get("property") for p in ps_list}
            for pid, pdata in self.properties.items():
                if pdata.get("account") == acc_res and f"properties/{pid}" not in known_pids:
                    ps_list.append({
                        "property": f"properties/{pid}",
                        "displayName": pdata.get("displayName", ""),
                        "parent": acc_res,
                    })
            acc_copy["propertySummaries"] = ps_list
            summaries.append(acc_copy)
        return summaries

    def get_property(self, property_id: str) -> dict:
        p = self.properties[property_id]
        return {
            "name": f"properties/{property_id}",
            "account": p.get("account", "accounts/123456789"),
            "displayName": p.get("displayName", f"site-{property_id}"),
            "timeZone": p.get("timeZone", "Asia/Shanghai"),
            "currencyCode": p.get("currencyCode", "USD"),
            "industryCategory": p.get("industryCategory", "TECHNOLOGY"),
        }

    def get_data_retention(self, property_id: str) -> dict:
        p = self.properties[property_id]
        return {
            "name": f"properties/{property_id}/dataRetentionSettings",
            "eventDataRetention": p.get("eventDataRetention", "TWO_MONTHS"),
            "userDataRetention": p.get("userDataRetention", "FOURTEEN_MONTHS"),
            "resetUserDataOnNewActivity": p.get("resetUserDataOnNewActivity", True),
        }

    def list_data_streams(self, property_id: str) -> list[dict]:
        return list(self.properties[property_id].get("streams", []))

    def list_key_events(self, property_id: str) -> list[dict]:
        return [{"eventName": ev} for ev in self.properties[property_id].get("keyEvents", [])]

    def list_custom_dimensions(self, property_id: str) -> list[dict]:
        return list(self.properties[property_id].get("customDimensions", []))

    def list_mp_secrets_metadata(self, stream_name: str) -> tuple[list[dict[str, str]], str]:
        pid = stream_name.split("/")[1]
        raw = self.properties[pid].get("mpSecrets", [])
        safe = [{"name": s["name"], "displayName": s["displayName"]} for s in raw]
        return safe, "v1beta"

    def create_property(self, *, account_resource: str, display_name: str, time_zone: str, currency_code: str, industry_category: str) -> dict:
        pid = str(self._next_pid)
        self._next_pid += 1
        self.writes.append(("create_property", {"account": account_resource, "displayName": display_name, "property_id": pid}))
        self.properties[pid] = {
            "account": account_resource,
            "displayName": display_name,
            "timeZone": time_zone,
            "currencyCode": currency_code,
            "industryCategory": industry_category,
            "eventDataRetention": "TWO_MONTHS",
            "userDataRetention": "FOURTEEN_MONTHS",
            "resetUserDataOnNewActivity": True,
            "streams": [],
            "keyEvents": ["purchase"],
            "customDimensions": [],
            "mpSecrets": [],
        }
        return {"name": f"properties/{pid}", "displayName": display_name}

    def create_web_data_stream(self, property_id: str, *, display_name: str, default_uri: str) -> dict:
        sid = str(self._next_sid)
        self._next_sid += 1
        mid = f"G-TEST{sid[-6:]}"
        stream = {
            "name": f"properties/{property_id}/dataStreams/{sid}",
            "type": "WEB_DATA_STREAM",
            "displayName": display_name,
            "webStreamData": {"measurementId": mid, "defaultUri": default_uri},
        }
        self.properties[property_id].setdefault("streams", []).append(stream)
        self.writes.append(("create_web_data_stream", {"property_id": property_id, "measurementId": mid, "defaultUri": default_uri}))
        return stream

    def update_data_retention(self, property_id: str, *, event_data_retention: str, reset_user_data_on_new_activity: bool = True, user_data_retention: str | None = None) -> dict:
        p = self.properties[property_id]
        p["eventDataRetention"] = event_data_retention
        p["resetUserDataOnNewActivity"] = reset_user_data_on_new_activity
        if user_data_retention:
            p["userDataRetention"] = user_data_retention
        self.writes.append(("update_data_retention", {"property_id": property_id, "eventDataRetention": event_data_retention}))
        return {"eventDataRetention": event_data_retention}

    def create_key_event(self, property_id: str, *, event_name: str, counting_method: str = "ONCE_PER_EVENT") -> dict:
        self.properties[property_id].setdefault("keyEvents", []).append(event_name)
        self.writes.append(("create_key_event", {"property_id": property_id, "eventName": event_name}))
        return {"eventName": event_name, "countingMethod": counting_method}

    def create_custom_dimension(self, property_id: str, dim: dict[str, str]) -> dict:
        entry = {
            "name": f"properties/{property_id}/customDimensions/{dim['parameterName']}",
            "parameterName": dim["parameterName"],
            "displayName": dim["displayName"],
            "description": dim.get("description", ""),
            "scope": dim.get("scope", "EVENT"),
        }
        self.properties[property_id].setdefault("customDimensions", []).append(entry)
        self.writes.append(("create_custom_dimension", {"property_id": property_id, "parameterName": dim["parameterName"]}))
        return entry

    def create_mp_secret(self, stream_name: str, *, display_name: str) -> tuple[dict, str]:
        pid = stream_name.split("/")[1]
        raw_secret = "SUPER_SECRET_MP_VALUE_9999"
        rec = {
            "name": f"{stream_name}/measurementProtocolSecrets/sec1",
            "displayName": display_name,
            "secretValue": raw_secret,
        }
        self.properties[pid].setdefault("mpSecrets", []).append(rec)
        self.writes.append(("create_mp_secret", {"stream_name": stream_name, "displayName": display_name}))
        return rec, "v1beta"


class TestGa4AdminProvision(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = gap.load_templates(gap.DEFAULT_TEMPLATES_PATH)

    def test_resolve_desired_spec_existing_hybrid_vs_new_quiz(self) -> None:
        # Existing hybrid game with custom goal_event should NOT inject generic game_complete
        spec_existing = gap.resolve_desired_spec(
            site_meta={"archetype": "hybrid-game-adsense-pro", "goal_event": "dive_complete"},
            templates=self.templates,
        )
        self.assertEqual(spec_existing["event_data_retention"], "FOURTEEN_MONTHS")
        self.assertIn("dive_complete", spec_existing["key_events"])
        self.assertIn("purchase", spec_existing["key_events"])
        self.assertNotIn("game_complete", spec_existing["key_events"])
        dim_names = [d["parameterName"] for d in spec_existing["custom_dimensions"]]
        self.assertEqual(dim_names, ["pro_source", "pro_tier", "pro_experiment"])
        self.assertTrue(spec_existing["needs_mp_secret"])

        # New quiz init without goal_event should get archetype defaults + CLI pack
        spec_new = gap.resolve_desired_spec(
            site_meta={},
            templates=self.templates,
            archetype_override="free-quiz-adsense",
            extra_packs=["ab_experiment"],
            extra_dimensions=["quiz_slug:Slug of active quiz"],
            for_init=True,
        )
        self.assertEqual(spec_new["key_events"], ["quiz_complete", "share"])
        self.assertEqual(
            [d["parameterName"] for d in spec_new["custom_dimensions"]],
            ["experiment", "variant", "quiz_slug"],
        )

    def test_invalid_inputs_raise_config_error(self) -> None:
        with self.assertRaises(gap.ConfigError):
            gap.resolve_desired_spec(site_meta={}, templates=self.templates, archetype_override="unknown-type")
        with self.assertRaises(gap.ConfigError):
            gap.resolve_desired_spec(site_meta={}, templates=self.templates, extra_packs=["no-such-pack"])
        with self.assertRaises(gap.ConfigError):
            gap.validate_event_name("123-bad-event")
        with self.assertRaises(gap.ConfigError):
            gap.parse_dimension_spec("bad-param-with-dash")

    def test_audit_detects_gaps_and_never_leaks_mp_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cs_path = t / "google-api.json"
            sites_path = t / "sites.json"
            cs_path.write_text(json.dumps({
                "properties": {
                    "example-game.app": {"gsc": "sc-domain:example-game.app", "ga4": "properties/111111"}
                }
            }), encoding="utf-8")
            sites_path.write_text(json.dumps({
                "sites": {
                    "example-game.app": {
                        "repo": str(t),
                        "archetype": "hybrid-game-adsense-pro",
                        "goal_event": "dive_complete",
                    }
                }
            }), encoding="utf-8")

            client = FakeAdminClient(properties={
                "111111": {
                    "account": "accounts/123456789",
                    "displayName": "example-game.app",
                    "eventDataRetention": "TWO_MONTHS",
                    "streams": [{
                        "name": "properties/111111/dataStreams/22222",
                        "type": "WEB_DATA_STREAM",
                        "webStreamData": {"measurementId": "G-GAME1111", "defaultUri": "https://example-game.app"},
                    }],
                    "keyEvents": ["purchase", "dive_complete"],
                    "customDimensions": [],
                    "mpSecrets": [{"name": "properties/111111/dataStreams/22222/measurementProtocolSecrets/1", "displayName": "cf", "secretValue": "TOP_SECRET_DO_NOT_LEAK"}],
                }
            })

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gap.main(
                    ["audit", "--sites-config", str(sites_path), "--claude-seo-config", str(cs_path), "--strict", "--format", "json"],
                    client=client,
                )
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertNotIn("TOP_SECRET_DO_NOT_LEAK", out)
            data = json.loads(out)
            diff = data["sites"][0]["diff"]
            self.assertIsNotNone(diff["retention_change"])
            self.assertEqual([d["parameterName"] for d in diff["missing_custom_dimensions"]], ["pro_source", "pro_tier", "pro_experiment"])
            self.assertEqual(client.writes, [])

    def test_sync_dry_run_then_apply_is_idempotent_and_registry_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo_dir = t / "my-tool"
            repo_dir.mkdir()
            cs_path = t / "google-api.json"
            sites_path = t / "sites.json"
            cs_path.write_text(json.dumps({
                "properties": {
                    "example-tool.org": {"gsc": "sc-domain:example-tool.org", "ga4": "properties/222222"}
                }
            }), encoding="utf-8")
            sites_path.write_text(json.dumps({
                "sites": {
                    "example-tool.org": {
                        "repo": str(repo_dir),
                        "archetype": "free-tool-adsense",
                        "goal_event": "search",
                        "ga4_key_events": ["search", "sheet_copy", "practice_song_select"],
                        "funnel_steps": ["page_view", "search", "practice_song_select"],
                    }
                }
            }), encoding="utf-8")

            client = FakeAdminClient(properties={
                "222222": {
                    "account": "accounts/123456789",
                    "displayName": "example-tool.org",
                    "eventDataRetention": "TWO_MONTHS",
                    "streams": [{
                        "name": "properties/222222/dataStreams/33333",
                        "type": "WEB_DATA_STREAM",
                        "webStreamData": {"measurementId": "G-TOOL2222", "defaultUri": "https://example-tool.org"},
                    }],
                    "keyEvents": ["purchase", "search"],
                    "customDimensions": [],
                    "mpSecrets": [],
                }
            })

            # 1. Dry-run makes zero writes
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gap.main(
                    ["sync", "--site", "example-tool.org", "--sites-config", str(sites_path), "--claude-seo-config", str(cs_path)],
                    client=client,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(client.writes, [])
            self.assertIn("DRY-RUN", buf.getvalue())

            # 2. Apply updates retention + creates only 2 missing keyEvents + backfills measurement_id
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = gap.main(
                    ["sync", "--site", "example-tool.org", "--apply", "--sites-config", str(sites_path), "--claude-seo-config", str(cs_path)],
                    client=client,
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(client.writes), 3)
            self.assertEqual(client.properties["222222"]["eventDataRetention"], "FOURTEEN_MONTHS")
            self.assertEqual(
                set(client.properties["222222"]["keyEvents"]),
                {"purchase", "search", "sheet_copy", "practice_song_select"},
            )
            saved_sites = json.loads(sites_path.read_text(encoding="utf-8"))
            entry = saved_sites["sites"]["example-tool.org"]
            self.assertEqual(entry["ga4_measurement_id"], "G-TOOL2222")
            self.assertEqual(entry["ga4_stream_id"], "33333")
            self.assertEqual(entry["funnel_steps"], ["page_view", "search", "practice_song_select"])

            # Verify site_registry.py reports 0 RED findings on updated sites.json
            reg_report = sr.audit_registry(sites_path, claude_seo_path=cs_path)
            self.assertEqual(reg_report["summary"]["red"], 0)

            # 3. Second apply makes ZERO additional writes (idempotent)
            client.writes.clear()
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = gap.main(
                    ["sync", "--site", "example-tool.org", "--apply", "--sites-config", str(sites_path), "--claude-seo-config", str(cs_path)],
                    client=client,
                )
            self.assertEqual(rc3, 0)
            self.assertEqual(client.writes, [])

    def test_init_creates_new_site_and_reuses_on_second_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo_dir = t / "brand-new-quiz"
            repo_dir.mkdir()
            cs_path = t / "google-api.json"
            sites_path = t / "sites.json"
            cs_path.write_text(json.dumps({"properties": {}}), encoding="utf-8")
            sites_path.write_text(json.dumps({"sites": {}}), encoding="utf-8")

            client = FakeAdminClient()

            # Dry-run creates nothing
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gap.main([
                    "init",
                    "--domain", "newquiz.org",
                    "--archetype", "free-quiz-adsense",
                    "--pack", "ab_experiment",
                    "--repo", str(repo_dir),
                    "--stack", "astro-cf",
                    "--sites-config", str(sites_path),
                    "--claude-seo-config", str(cs_path),
                ], client=client)
            self.assertEqual(rc, 0)
            self.assertEqual(client.writes, [])

            # Apply creates property + web stream + retention + 2 keyEvents + 2 dims + writes both registries
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = gap.main([
                    "init",
                    "--domain", "newquiz.org",
                    "--archetype", "free-quiz-adsense",
                    "--pack", "ab_experiment",
                    "--repo", str(repo_dir),
                    "--stack", "astro-cf",
                    "--apply",
                    "--sites-config", str(sites_path),
                    "--claude-seo-config", str(cs_path),
                    "--format", "json",
                ], client=client)
            self.assertEqual(rc2, 0)
            res = json.loads(buf2.getvalue())
            pid = res["property_id"]
            self.assertTrue(pid.isdigit())
            self.assertFalse(res["reused_property"])
            self.assertTrue(res["measurement_id"].startswith("G-TEST"))
            self.assertIn("search-console", res["manual_links"]["search_console"])
            self.assertIn("adsense", res["manual_links"]["adsense"])

            cs_data = json.loads(cs_path.read_text(encoding="utf-8"))
            self.assertEqual(cs_data["properties"]["newquiz.org"]["ga4"], f"properties/{pid}")
            self.assertEqual(cs_data["properties"]["newquiz.org"]["gsc"], "sc-domain:newquiz.org")

            st_data = json.loads(sites_path.read_text(encoding="utf-8"))
            self.assertEqual(st_data["sites"]["newquiz.org"]["archetype"], "free-quiz-adsense")
            self.assertEqual(st_data["sites"]["newquiz.org"]["ga4_measurement_id"], res["measurement_id"])

            # Re-running init --apply must REUSE property and make 0 write calls!
            client.writes.clear()
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = gap.main([
                    "init",
                    "--domain", "newquiz.org",
                    "--archetype", "free-quiz-adsense",
                    "--pack", "ab_experiment",
                    "--apply",
                    "--sites-config", str(sites_path),
                    "--claude-seo-config", str(cs_path),
                    "--format", "json",
                ], client=client)
            self.assertEqual(rc3, 0)
            res3 = json.loads(buf3.getvalue())
            self.assertTrue(res3["reused_property"])
            self.assertEqual(res3["property_id"], pid)
            self.assertEqual(client.writes, [])

    def test_create_mp_secret_masks_and_pushes_proxy_free_to_cloudflare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cs_path = t / "google-api.json"
            sites_path = t / "sites.json"
            cs_path.write_text(json.dumps({
                "properties": {"paid-app.com": {"gsc": "sc-domain:paid-app.com", "ga4": "properties/333333"}}
            }), encoding="utf-8")
            sites_path.write_text(json.dumps({"sites": {"paid-app.com": {"archetype": "paid-saas-subscription"}}}), encoding="utf-8")

            client = FakeAdminClient(properties={
                "333333": {
                    "account": "accounts/123456789",
                    "displayName": "paid-app.com",
                    "streams": [{
                        "name": "properties/333333/dataStreams/44444",
                        "type": "WEB_DATA_STREAM",
                        "webStreamData": {"measurementId": "G-PAID3333", "defaultUri": "https://paid-app.com"},
                    }],
                    "keyEvents": ["purchase"],
                    "customDimensions": [],
                    "mpSecrets": [],
                }
            })

            captured = {}

            def fake_run(cmd, *, input=None, text=None, capture_output=None, env=None, timeout=None):
                captured["cmd"] = cmd
                captured["input"] = input
                captured["env"] = env
                return mock.Mock(returncode=0, stdout="ok", stderr="")

            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:7890", "HTTPS_PROXY": "http://127.0.0.1:7890"}):
                with mock.patch("ga4_admin_provision.subprocess.run", side_effect=fake_run):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = gap.main([
                            "create-mp-secret",
                            "--site", "paid-app.com",
                            "--display-name", "cf-webhook",
                            "--push-cf-pages", "paid-app-pages",
                            "--apply",
                            "--sites-config", str(sites_path),
                            "--claude-seo-config", str(cs_path),
                        ], client=client)

            out = buf.getvalue()
            self.assertEqual(rc, 0)
            # Raw secret must NOT appear in stdout when --print-secret is not passed
            self.assertNotIn("SUPER_SECRET_MP_VALUE_9999", out)
            self.assertIn("SUPE...9999", out)
            # Proxy vars must be stripped when invoking wrangler
            self.assertNotIn("HTTP_PROXY", captured["env"])
            self.assertNotIn("HTTPS_PROXY", captured["env"])
            self.assertEqual(captured["env"].get("NO_PROXY"), "*")
            self.assertEqual(captured["input"], "SUPER_SECRET_MP_VALUE_9999\n")
            self.assertEqual(captured["cmd"], ["npx", "wrangler", "pages", "secret", "put", "GA4_API_SECRET", "--project-name", "paid-app-pages"])

            # Second call without --force must skip creating duplicate secret
            client.writes.clear()
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = gap.main([
                    "create-mp-secret",
                    "--site", "paid-app.com",
                    "--apply",
                    "--sites-config", str(sites_path),
                    "--claude-seo-config", str(cs_path),
                ], client=client)
            self.assertEqual(rc2, 0)
            self.assertEqual(client.writes, [])
            self.assertIn("已跳过", buf2.getvalue())

    def test_client_retries_429_and_falls_back_to_v1alpha_for_mp_secrets(self) -> None:
        responses = [
            mock.Mock(status_code=429, text="Rate limit", json=lambda: {"error": {"message": "Quota"}}),
            mock.Mock(status_code=200, text='{"dataStreams": []}', json=lambda: {"dataStreams": []}),
            mock.Mock(status_code=404, text="Not found", json=lambda: {"error": {"message": "Not found"}}),
            mock.Mock(
                status_code=200,
                text='{"measurementProtocolSecrets": [{"name": "s/1", "displayName": "hook", "secretValue": "SECRET_XYZ"}]}',
                json=lambda: {"measurementProtocolSecrets": [{"name": "s/1", "displayName": "hook", "secretValue": "SECRET_XYZ"}]},
            ),
        ]
        fake_session = mock.Mock()
        fake_session.request.side_effect = responses

        with mock.patch("ga4_admin_provision.time.sleep"):
            client = gap.GA4AdminClient("fake-token", sleep_ms=0, max_retries=2, session=fake_session)
            streams = client.list_data_streams("123")
            self.assertEqual(streams, [])
            secrets, api_ver = client.list_mp_secrets_metadata("properties/123/dataStreams/456")
            self.assertEqual(api_ver, "v1alpha")
            self.assertEqual(secrets, [{"name": "s/1", "displayName": "hook"}])
            self.assertNotIn("secretValue", secrets[0])


if __name__ == "__main__":
    unittest.main()
