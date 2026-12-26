#!/usr/bin/env python3
"""Unit tests for scripts/gsc_domain_onboard.py (fully offline, mock Cloudflare/Google/DoH)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import gsc_domain_onboard as gdo  # noqa: E402


class FakeCloudflareClient:
    def __init__(self, *, zones: dict[str, dict] | None = None, txt_records: dict[str, list[str]] | None = None, pages_domains: dict[str, list[str]] | None = None):
        self.account_id = "acc_test_123"
        self.zones = zones if zones is not None else {}
        self.txt_records = txt_records if txt_records is not None else {}
        self.pages_domains = pages_domains if pages_domains is not None else {}
        self.writes: list[tuple[str, dict]] = []

    def verify_token(self) -> dict:
        return {"status": "active"}

    def find_zone(self, domain: str) -> dict | None:
        return self.zones.get(domain)

    def create_zone(self, domain: str, account_id: str | None = None) -> dict:
        z = {"id": f"zone_{domain}", "name": domain, "status": "active", "name_servers": ["ns1.cf.test", "ns2.cf.test"]}
        self.zones[domain] = z
        self.writes.append(("create_zone", {"domain": domain}))
        return z

    def list_txt_records(self, zone_id: str, domain: str) -> list[dict]:
        return [{"content": f'"{val}"'} for val in self.txt_records.get(zone_id, [])]

    def create_txt_record(self, zone_id: str, domain: str, content: str, *, ttl: int = 120) -> dict:
        self.txt_records.setdefault(zone_id, []).append(content)
        self.writes.append(("create_txt_record", {"zone_id": zone_id, "domain": domain, "content": content, "ttl": ttl}))
        return {"id": "rec_1", "content": content}

    def list_pages_domains(self, project_name: str, account_id: str | None = None) -> list[dict]:
        return [{"name": d} for d in self.pages_domains.get(project_name, [])]

    def add_pages_domain(self, project_name: str, domain: str, account_id: str | None = None) -> dict:
        self.pages_domains.setdefault(project_name, []).append(domain)
        self.writes.append(("add_pages_domain", {"project": project_name, "domain": domain}))
        return {"name": domain}


class FakeGoogleClient:
    def __init__(self, *, verified: dict[str, list[str]] | None = None, gsc_sites: set[str] | None = None, sitemaps: dict[str, set[str]] | None = None, fail_verify_times: int = 0):
        self.verified = verified if verified is not None else {}
        self.gsc_sites = gsc_sites if gsc_sites is not None else set()
        self.sitemaps = sitemaps if sitemaps is not None else {}
        self.fail_verify_times = fail_verify_times
        self._verify_calls = 0
        self.writes: list[tuple[str, dict]] = []

    def list_verified_resources(self) -> list[dict]:
        return [{"site": {"type": "INET_DOMAIN", "identifier": d}, "owners": owners} for d, owners in self.verified.items()]

    def get_web_resource(self, domain: str) -> dict | None:
        if domain not in self.verified:
            return None
        return {"site": {"type": "INET_DOMAIN", "identifier": domain}, "owners": list(self.verified[domain])}

    def get_dns_txt_token(self, domain: str) -> str:
        return f"google-site-verification=token_{domain.replace('.', '_')}"

    def verify_dns_txt(self, domain: str) -> dict:
        self._verify_calls += 1
        if self._verify_calls <= self.fail_verify_times:
            raise gdo.ApiError("Google", 400, "Could not find your verification token in DNS TXT records.")
        self.verified[domain] = ["owner@example.com"]
        self.writes.append(("verify_dns_txt", {"domain": domain}))
        return {"site": {"type": "INET_DOMAIN", "identifier": domain}, "owners": list(self.verified[domain])}

    def update_web_resource_owners(self, domain: str, owners: list[str]) -> dict:
        self.verified[domain] = list(owners)
        self.writes.append(("update_web_resource_owners", {"domain": domain, "owners": list(owners)}))
        return {"owners": list(owners)}

    def list_gsc_sites(self) -> list[dict]:
        return [{"siteUrl": u, "permissionLevel": "siteOwner"} for u in sorted(self.gsc_sites)]

    def add_gsc_site(self, site_url: str) -> dict:
        self.gsc_sites.add(site_url)
        self.writes.append(("add_gsc_site", {"site_url": site_url}))
        return {}

    def list_sitemaps(self, site_url: str) -> list[dict]:
        return [{"path": p} for p in sorted(self.sitemaps.get(site_url, set()))]

    def submit_sitemap(self, site_url: str, feedpath: str) -> dict:
        self.sitemaps.setdefault(site_url, set()).add(feedpath)
        self.writes.append(("submit_sitemap", {"site_url": site_url, "feedpath": feedpath}))
        return {}


class TestGscDomainOnboard(unittest.TestCase):
    def test_placeholder_cf_token_raises_friendly_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cloudflare.json"
            p.write_text(json.dumps({"account_id": "abc", "api_token": "替换成你的_Cloudflare_API_Token"}), encoding="utf-8")
            with self.assertRaises(gdo.ConfigError) as ctx:
                gdo.load_cloudflare_config(str(p))
            self.assertIn("占位文案", str(ctx.exception))

    def test_scopes_are_valid_google_urls(self) -> None:
        self.assertIn("https://www.googleapis.com/auth/siteverification", gdo.GSC_ONBOARD_SCOPES)
        self.assertIn("https://www.googleapis.com/auth/webmasters", gdo.GSC_ONBOARD_SCOPES)
        self.assertNotIn("https://googleapis.com", gdo.GSC_ONBOARD_SCOPES)

    def test_onboard_dry_run_then_apply_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            sa_path = t / "sa.json"
            sa_path.write_text(json.dumps({"type": "service_account", "client_email": "bot@test.iam.gserviceaccount.com"}), encoding="utf-8")
            cs_path = t / "google-api.json"
            cs_path.write_text(json.dumps({
                "service_account_path": str(sa_path),
                "properties": {"newtool.org": {"ga4": "properties/999999"}},
            }), encoding="utf-8")

            cf = FakeCloudflareClient(zones={
                "newtool.org": {"id": "z1", "name": "newtool.org", "status": "active", "name_servers": ["ns1.cf", "ns2.cf"]}
            })
            gsc = FakeGoogleClient(fail_verify_times=1)
            doh_fn = lambda dom: list(cf.txt_records.get("z1", []))  # noqa: E731

            # 1. Dry-run executes ZERO writes
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gdo.main(
                    [
                        "onboard",
                        "--domain", "newtool.org",
                        "--pages-project", "newtool-pages",
                        "--claude-seo-config", str(cs_path),
                    ],
                    cf_client=cf,
                    gsc_client=gsc,
                    doh_fn=doh_fn,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(cf.writes, [])
            self.assertEqual(gsc.writes, [])
            self.assertIn("DRY-RUN", buf.getvalue())

            # 2. Apply writes Pages domain + TXT + retries verify + delegates SA owner + adds GSC + submits sitemap + preserves ga4 in google-api.json
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = gdo.main(
                    [
                        "onboard",
                        "--domain", "newtool.org",
                        "--pages-project", "newtool-pages",
                        "--claude-seo-config", str(cs_path),
                        "--apply",
                        "--format", "json",
                    ],
                    cf_client=cf,
                    gsc_client=gsc,
                    doh_fn=doh_fn,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(rc2, 0)
            res = json.loads(buf2.getvalue())
            self.assertTrue(res["ok"])
            self.assertEqual([w[0] for w in cf.writes], ["add_pages_domain", "create_txt_record"])
            self.assertEqual(
                [w[0] for w in gsc.writes],
                ["verify_dns_txt", "update_web_resource_owners", "add_gsc_site", "submit_sitemap"],
            )
            self.assertIn("bot@test.iam.gserviceaccount.com", gsc.verified["newtool.org"])
            self.assertIn("owner@example.com", gsc.verified["newtool.org"])

            # Local google-api.json must preserve existing ga4 while adding gsc
            saved_cs = json.loads(cs_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_cs["properties"]["newtool.org"]["ga4"], "properties/999999")
            self.assertEqual(saved_cs["properties"]["newtool.org"]["gsc"], "sc-domain:newtool.org")

            # 3. Second --apply is 100% idempotent (0 writes)
            cf.writes.clear()
            gsc.writes.clear()
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = gdo.main(
                    [
                        "onboard",
                        "--domain", "newtool.org",
                        "--pages-project", "newtool-pages",
                        "--claude-seo-config", str(cs_path),
                        "--apply",
                    ],
                    cf_client=cf,
                    gsc_client=gsc,
                    doh_fn=doh_fn,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(rc3, 0)
            self.assertEqual(cf.writes, [])
            self.assertEqual(gsc.writes, [])

    def test_verify_timeout_exits_nonzero_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cs_path = Path(tmp) / "google-api.json"
            cs_path.write_text(json.dumps({"properties": {}}), encoding="utf-8")

            cf = FakeCloudflareClient(zones={
                "pending.org": {"id": "zp", "name": "pending.org", "status": "pending", "name_servers": ["ns1.cf"]}
            })
            gsc = FakeGoogleClient(fail_verify_times=99)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gdo.main(
                    [
                        "onboard",
                        "--domain", "pending.org",
                        "--verify-retries", "2",
                        "--doh-polls", "1",
                        "--claude-seo-config", str(cs_path),
                        "--apply",
                    ],
                    cf_client=cf,
                    gsc_client=gsc,
                    doh_fn=lambda _: [],
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(rc, 1)
            out = buf.getvalue()
            self.assertIn("尚未 active", out)
            self.assertIn("幂等续跑", out)
            # Must NOT attempt to add GSC site when verification failed
            self.assertNotIn("add_gsc_site", [w[0] for w in gsc.writes])

    def test_check_and_status_subcommands(self) -> None:
        cf = FakeCloudflareClient(
            zones={"ready.org": {"id": "zr", "name": "ready.org", "status": "active", "name_servers": ["ns1.cf"]}},
            txt_records={"zr": ["google-site-verification=abc123"]},
        )
        gsc = FakeGoogleClient(
            verified={"ready.org": ["owner@example.com"]},
            gsc_sites={"sc-domain:ready.org"},
            sitemaps={"sc-domain:ready.org": {"https://ready.org/sitemap.xml"}},
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gdo.main(["status", "--domain", "ready.org", "--format", "json"], cf_client=cf, gsc_client=gsc, doh_fn=lambda _: ["google-site-verification=abc123"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["site_verification"]["verified"])
        self.assertTrue(data["gsc_property"]["present"])
        self.assertEqual(data["gsc_property"]["sitemaps"], ["https://ready.org/sitemap.xml"])

    def test_discover_oauth_client_reuses_google_ads_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            tok_ads = t / "token_ads.json"
            tok_ads.write_text(json.dumps({"client_id": "cid_123", "client_secret": "csec_456"}), encoding="utf-8")
            gads = t / "google-ads.json"
            gads.write_text(json.dumps({"token_file": str(tok_ads)}), encoding="utf-8")
            cfg, src = gdo.discover_oauth_client_config(google_ads_config_path=gads)
            self.assertEqual(cfg["client_id"], "cid_123")
            self.assertEqual(cfg["client_secret"], "csec_456")
            self.assertIn("token_file", src)


if __name__ == "__main__":
    unittest.main()
