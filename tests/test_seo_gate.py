import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import seo_gate as gate


def _write_page(dist: Path, rel_path: str, html_body: str) -> None:
    target = dist / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html_body, encoding="utf-8")


def _write_sitemap(dist: Path, urls: list[str]) -> None:
    locs = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{locs}</urlset>"
    )
    (dist / "sitemap-0.xml").write_text(xml, encoding="utf-8")


def _unique_words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}w{i}" for i in range(count))


class TestSeoGate(unittest.TestCase):
    def test_clean_tool_and_guide_site_passes_all_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head>
                <title>NovaGame: Play Free Daily Word Puzzle</title>
                <link rel="canonical" href="https://novagame.test/">
                </head><body><main>
                <h1>NovaGame</h1>
                <input type="text" placeholder="Type guess">
                <article><p>{_unique_words("home", 450)}</p>
                <a href="/guides/scoring/">Scoring Guide</a></article>
                </main></body></html>""",
            )
            _write_page(
                dist,
                "guides/scoring/index.html",
                f"""<!doctype html><html><head>
                <title>NovaGame Scoring Rules & Depth Chart</title>
                <link rel="canonical" href="https://novagame.test/guides/scoring/">
                </head><body><main>
                <h1>NovaGame Scoring Rules</h1>
                <article><p>{_unique_words("score", 600)}</p>
                <a href="/">Play NovaGame</a></article>
                </main></body></html>""",
            )
            _write_sitemap(dist, ["https://novagame.test/", "https://novagame.test/guides/scoring/"])

            rc = gate.main(["--dist", str(dist), "--format", "json"])
            self.assertEqual(rc, 0)

    def test_catches_all_five_gate_violations_and_ratchet_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            shared_boilerplate = _unique_words("shared", 200)

            # 1. Homepage (links to pages so they aren't orphans)
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head>
                <title>DemoGame Home</title>
                <link rel="canonical" href="https://demo.test/">
                </head><body><main>
                <h1>DemoGame</h1>
                <input type="text">
                <article><p>{_unique_words("root", 450)}</p>
                <a href="/blitz/">Blitz</a>
                <a href="/modes/blitz-mode/">Blitz Guide</a>
                <a href="/heavy/">Heavy</a>
                <a href="/packs/alpha/">Alpha</a>
                <a href="/packs/beta/">Beta</a>
                </article></main></body></html>""",
            )

            # 2. Overlong + pseudo-academic tool page + twin cannibalization with /modes/blitz-mode/
            _write_page(
                dist,
                "blitz/index.html",
                f"""<!doctype html><html><head>
                <title>Play DemoGame Blitz Online</title>
                <link rel="canonical" href="https://demo.test/blitz/">
                </head><body><main>
                <h1>DemoGame Blitz</h1>
                <canvas id="board"></canvas>
                <article>
                  <h2>Peer-Reviewed Academic References</h2>
                  <p>{_unique_words("blitztool", 2150)}</p>
                </article></main></body></html>""",
            )
            _write_page(
                dist,
                "modes/blitz-mode/index.html",
                f"""<!doctype html><html><head>
                <title>DemoGame Blitz Mode Guide & Rules</title>
                <link rel="canonical" href="https://demo.test/modes/blitz-mode/">
                </head><body><main>
                <h1>DemoGame Blitz Mode Guide</h1>
                <article><p>{_unique_words("blitzguide", 600)}</p></article>
                </main></body></html>""",
            )

            # 3. Oversized HTML payload (>250 KB)
            huge_details = "<details>" + ("<span>item</span>" * 20000) + "</details>"
            _write_page(
                dist,
                "heavy/index.html",
                f"""<!doctype html><html><head>
                <title>Heavy Payload Answers</title>
                <link rel="canonical" href="https://demo.test/heavy/">
                </head><body><main>
                <h1>Heavy Answers</h1>
                {huge_details}
                <article><p>{_unique_words("heavy", 500)}</p></article>
                </main></body></html>""",
            )

            # 4. Template overlap cluster under /packs/*
            for name in ("alpha", "beta"):
                _write_page(
                    dist,
                    f"packs/{name}/index.html",
                    f"""<!doctype html><html><head>
                    <title>DemoGame {name.title()} Pack</title>
                    <link rel="canonical" href="https://demo.test/packs/{name}/">
                    </head><body><main>
                    <h1>{name.title()} Pack</h1>
                    <input type="text">
                    <article><p>{shared_boilerplate} {_unique_words(name, 160)}</p></article>
                    </main></body></html>""",
                )

            # 5. Contradictory sitemap + noindex page
            _write_page(
                dist,
                "oops/index.html",
                """<!doctype html><html><head>
                <title>Oops Noindex Page</title>
                <meta name="robots" content="noindex, nofollow">
                <link rel="canonical" href="https://demo.test/oops/">
                </head><body><main><h1>Oops</h1></main></body></html>""",
            )

            _write_sitemap(
                dist,
                [
                    "https://demo.test/",
                    "https://demo.test/blitz/",
                    "https://demo.test/modes/blitz-mode/",
                    "https://demo.test/heavy/",
                    "https://demo.test/packs/alpha/",
                    "https://demo.test/packs/beta/",
                    "https://demo.test/oops/",
                ],
            )

            records, findings = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            self.assertEqual(len(records), 7)

            red_gates = {f.gate for f in findings if f.severity == "RED"}
            self.assertEqual(
                red_gates,
                {"page_budget", "payload_bloat", "template_overlap", "intent_cannibalization", "index_hygiene"},
            )

            # Strict fails (exit 1), warn-only succeeds (exit 0)
            self.assertEqual(gate.main(["--dist", str(dist)]), 1)
            self.assertEqual(gate.main(["--dist", str(dist), "--warn-only"]), 0)

            # Write baseline -> ratchet mode now exits 0 with zero NEW RED findings
            baseline_file = dist / "seo-gate-baseline.json"
            gate.write_baseline(findings, baseline_file)
            self.assertEqual(gate.main(["--dist", str(dist), "--baseline", str(baseline_file)]), 0)

            # Introduce a brand-new RED violation -> ratchet mode catches it and exits 1
            _write_page(
                dist,
                "broken/index.html",
                """<!doctype html><html><head><title></title></head><body><main></main></body></html>""",
            )
            _write_sitemap(
                dist,
                [
                    "https://demo.test/",
                    "https://demo.test/blitz/",
                    "https://demo.test/modes/blitz-mode/",
                    "https://demo.test/heavy/",
                    "https://demo.test/packs/alpha/",
                    "https://demo.test/packs/beta/",
                    "https://demo.test/oops/",
                    "https://demo.test/broken/",
                ],
            )
            self.assertEqual(gate.main(["--dist", str(dist), "--baseline", str(baseline_file)]), 1)

            # Verify fixed baseline detection when /oops/ is removed from sitemap
            _write_sitemap(
                dist,
                [
                    "https://demo.test/",
                    "https://demo.test/blitz/",
                    "https://demo.test/modes/blitz-mode/",
                    "https://demo.test/heavy/",
                    "https://demo.test/packs/alpha/",
                    "https://demo.test/packs/beta/",
                ],
            )
            _, after_fix_findings = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            _, fixed_keys = gate.apply_baseline(after_fix_findings, baseline_file)
            self.assertIn("index_hygiene:sitemap_noindex:/oops/", fixed_keys)

    def test_base_url_mode_for_nextjs_ssr_server(self) -> None:
        routes: dict[str, tuple[int, str, str]] = {
            "/sitemap.xml": (
                200,
                "application/xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>https://nextgame.example/</loc></url>"
                "<url><loc>https://nextgame.example/guides/rules/</loc></url>"
                "<url><loc>https://nextgame.example/missing-route/</loc></url>"
                "<url><loc>https://nextgame.example/old-mode/</loc></url>"
                "</urlset>",
            ),
            "/": (
                200,
                "text/html; charset=utf-8",
                f"""<!doctype html><html><head>
                <title>NextGame: Play Free Online Puzzle</title>
                <link rel="canonical" href="https://nextgame.example/">
                </head><body><main>
                <h1>NextGame</h1>
                <input type="text">
                <article><p>{_unique_words("nxhome", 450)}</p>
                <a href="https://nextgame.example/guides/rules/">Rules Guide</a>
                <a href="/old-mode/">Old Mode</a></article>
                </main></body></html>""",
            ),
            "/guides/rules/": (
                200,
                "text/html; charset=utf-8",
                f"""<!doctype html><html><head>
                <title>NextGame Rules & Scoring Breakdown</title>
                <link rel="canonical" href="https://nextgame.example/guides/rules/">
                </head><body><main>
                <h1>NextGame Rules</h1>
                <article><p>{_unique_words("nxrules", 500)}</p>
                <a href="/">Play NextGame</a></article>
                </main></body></html>""",
            ),
            "/new-mode/": (
                200,
                "text/html; charset=utf-8",
                f"""<!doctype html><html><head>
                <title>NextGame New Mode</title>
                <link rel="canonical" href="https://nextgame.example/new-mode/">
                </head><body><main>
                <h1>NextGame New Mode</h1>
                <article><p>{_unique_words("nxnew", 450)}</p></article>
                </main></body></html>""",
            ),
        }

        class MockNextHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/old-mode/":
                    self.send_response(301)
                    self.send_header("Location", "/new-mode/")
                    self.end_headers()
                    return
                entry = routes.get(self.path)
                if not entry:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, ctype, body = entry
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockNextHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            records, findings = gate.scan_live_site(base_url, dict(gate.DEFAULT_CONFIG))
            self.assertEqual(len(records), 4)
            keys = {f.key for f in findings}
            self.assertIn("index_hygiene:http_error:/missing-route/", keys)
            self.assertIn("index_hygiene:redirect:/old-mode/", keys)
            # Clean homepage & rules page (canonical with prod domain matches path) should have zero errors
            self.assertFalse(any(f.target in ("/", "/guides/rules/") for f in findings))
            # CLI strict exits 1 due to /missing-route/ HTTP 404
            self.assertEqual(gate.main(["--base-url", base_url, "--format", "json"]), 1)
            self.assertEqual(gate.main(["--base-url", base_url, "--warn-only"]), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_detect_project_target_astro_and_nextjs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Empty project -> none
            self.assertEqual(gate.detect_project_target(root), ("none", None))

            # Next.js SSR (.next/BUILD_ID) -> serve
            (root / ".next").mkdir()
            (root / ".next" / "BUILD_ID").write_text("build123", encoding="utf-8")
            kind, cmd = gate.detect_project_target(root)
            self.assertEqual(kind, "serve")
            self.assertIn("start", cmd)
            self.assertIn("{port}", cmd)

            # Next.js static export (out/) takes precedence over .next/
            (root / "out").mkdir()
            (root / "out" / "index.html").write_text("<html></html>", encoding="utf-8")
            self.assertEqual(gate.detect_project_target(root), ("dist", root / "out"))

            # Astro static (dist/) takes top precedence
            (root / "dist").mkdir()
            (root / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")
            self.assertEqual(gate.detect_project_target(root), ("dist", root / "dist"))

    def test_project_auto_detect_astro_loads_config_and_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            dist = project / "dist"
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head><title>Astro Game</title>
                <link rel="canonical" href="https://example.com/" /></head>
                <body><main><h1>Astro Game</h1><canvas></canvas>
                <p>{_unique_words("home", 120)}</p></main></body></html>""",
            )
            _write_page(
                dist,
                "thin/index.html",
                """<!doctype html><html><head><title>Thin Guide</title>
                <link rel="canonical" href="https://example.com/thin/" /></head>
                <body><main><h1>Thin Guide</h1><p>Too short.</p></main></body></html>""",
            )
            _write_sitemap(dist, ["https://example.com/", "https://example.com/thin/"])

            # Strict fails due to thin content RED
            self.assertEqual(gate.main(["--project", str(project)]), 1)

            # Write baseline into project root
            baseline_file = project / "seo-gate-baseline.json"
            self.assertEqual(
                gate.main(["--project", str(project), "--write-baseline", str(baseline_file), "--warn-only"]),
                0,
            )
            self.assertTrue(baseline_file.is_file())

            # --project auto-loads seo-gate-baseline.json and passes in ratchet mode
            self.assertEqual(gate.main(["--project", str(project)]), 0)

            # --no-baseline forces strict mode even when baseline exists
            self.assertEqual(gate.main(["--project", str(project), "--no-baseline"]), 1)

    def test_serve_cmd_boots_and_stops_local_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp)
            _write_page(
                site,
                "index.html",
                f"""<!doctype html><html><head><title>SSR Tool</title>
                <link rel="canonical" href="https://example.com/" /></head>
                <body><main><h1>SSR Tool</h1><canvas></canvas>
                <p>{_unique_words("ssr", 150)}</p></main></body></html>""",
            )
            _write_sitemap(site, ["https://example.com/"])

            serve_cmd = f'"{sys.executable}" -m http.server {{port}} --bind 127.0.0.1 --directory "{site}"'
            rc = gate.main(["--serve-cmd", serve_cmd, "--serve-timeout", "10", "--format", "json"])
            self.assertEqual(rc, 0)

    def test_serve_cmd_early_exit_returns_error_fast(self) -> None:
        rc = gate.main(["--serve-cmd", f'"{sys.executable}" -c "import sys; sys.exit(3)"', "--serve-timeout", "5"])
        self.assertEqual(rc, 2)

    def test_nav_sidebar_inside_main_excluded_from_overlap_while_article_header_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            shared_sidebar = " ".join(f"sidebar item {i} navigation link" for i in range(120))
            _write_page(
                dist,
                "wiki/alpha/index.html",
                f"""<!doctype html><html><head><title>Alpha Guide</title>
                <link rel="canonical" href="https://example.com/wiki/alpha/" /></head>
                <body><main>
                <article><header><h1>Alpha Guide</h1><p>{_unique_words("alphalead", 40)}</p></header>
                <p>{_unique_words("alphabody", 260)}</p>
                <a href="/wiki/beta/">Beta Guide</a></article>
                <nav aria-label="Wiki sidebar">{shared_sidebar}</nav>
                </main></body></html>""",
            )
            _write_page(
                dist,
                "wiki/beta/index.html",
                f"""<!doctype html><html><head><title>Beta Guide</title>
                <link rel="canonical" href="https://example.com/wiki/beta/" /></head>
                <body><main>
                <article><header><h1>Beta Guide</h1><p>{_unique_words("betalead", 40)}</p></header>
                <p>{_unique_words("betabody", 260)}</p>
                <a href="/wiki/alpha/">Alpha Guide</a></article>
                <nav aria-label="Wiki sidebar">{shared_sidebar}</nav>
                </main></body></html>""",
            )
            _write_sitemap(dist, ["https://example.com/wiki/alpha/", "https://example.com/wiki/beta/"])

            records, findings = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            overlap_findings = [f for f in findings if f.gate == "template_overlap"]
            self.assertEqual(overlap_findings, [])
            by_path = {r.path: r for r in records}
            self.assertGreaterEqual(by_path["/wiki/alpha/"].article_words, 300)
            self.assertLess(by_path["/wiki/alpha/"].main_words, 350)

    def test_gate6_onpage_tdh_intent_catches_drift_stuffing_and_multi_h1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            dist = project / "dist"
            # Page 1: clean, well-aligned page -> GREEN
            _write_page(
                dist,
                "packs/movies/index.html",
                f"""<!doctype html><html><head>
                <title>Krillion Movies Pack: Play At the Movies Trivia Free</title>
                <meta name="description" content="Play the Krillion Movies pack (At the Movies) free online. Score 100-point rare answers across cinema, film directors, and classic Hollywood prompts." />
                <link rel="canonical" href="https://example.com/packs/movies/" /></head>
                <body><main><h1>Krillion Movies Pack: At the Movies Trivia</h1><canvas></canvas>
                <p>Play Krillion movies online with cinema and film prompts. {_unique_words("cinema", 160)}</p>
                <a href="/packs/drift/">Drift</a><a href="/packs/stuffed/">Stuffed</a><a href="/packs/multiword/">Multiword</a></main></body></html>""",
            )
            # Page 2: topic drift (0 body occurrences of primary) + missing synonyms + multi H1
            _write_page(
                dist,
                "packs/drift/index.html",
                f"""<!doctype html><html><head>
                <title>Generic Trivia Pack</title>
                <meta name="description" content="Short desc." />
                <link rel="canonical" href="https://example.com/packs/drift/" /></head>
                <body><main><h1>First Heading</h1><h1>Second Heading</h1><canvas></canvas>
                <p>{_unique_words("unrelated", 140)}</p>
                <a href="/packs/movies/">Movies</a></main></body></html>""",
            )
            # Page 3: elevated density (>3.5% warn and >5.0% strict red; reference-only YELLOW by default)
            stuffed = " ".join(["rare trivia"] * 12)
            _write_page(
                dist,
                "packs/stuffed/index.html",
                f"""<!doctype html><html><head>
                <title>Rare Trivia Challenge Online: Play Free Daily Mode</title>
                <meta name="description" content="Play Rare Trivia free online with daily rounds, obscure answers, and instant scoring across curated prompts." />
                <link rel="canonical" href="https://example.com/packs/stuffed/" /></head>
                <body><main><h1>Rare Trivia Challenge</h1><canvas></canvas>
                <p>{stuffed} {_unique_words("filler", 120)}</p>
                <a href="/packs/movies/">Movies</a></main></body></html>""",
            )
            # Page 4: multi-word 3-gram phrase at ~3.0% AITDK occurrence freq (~9.0% token share) -> GREEN
            multiword_body = " ".join(["roblox piano sheets"] * 11)
            _write_page(
                dist,
                "packs/multiword/index.html",
                f"""<!doctype html><html><head>
                <title>Roblox Piano Sheets - 1,300+ Free Copy Paste Notes</title>
                <meta name="description" content="Free Roblox piano sheets with copy and paste letter notes, easy beginner tracks, and instant online keyboard practice." />
                <link rel="canonical" href="https://example.com/packs/multiword/" /></head>
                <body><main><h1>Free Roblox Piano Sheets</h1><canvas></canvas>
                <p>{multiword_body} {_unique_words("melody", 360)}</p>
                <a href="/packs/movies/">Movies</a></main></body></html>""",
            )
            _write_sitemap(
                dist,
                [
                    "https://example.com/packs/movies/",
                    "https://example.com/packs/drift/",
                    "https://example.com/packs/stuffed/",
                    "https://example.com/packs/multiword/",
                ],
            )
            kw_file = project / "seo-gate-keywords.json"
            kw_file.write_text(
                json.dumps(
                    {
                        "/packs/movies/": {
                            "primary": "krillion movies",
                            "synonyms": ["at the movies", "cinema", "film"],
                        },
                        "/packs/drift/": {
                            "primary": "krillion geography",
                            "synonyms": ["geography game", "countries", "capitals"],
                        },
                        "/packs/stuffed/": {
                            "primary": "rare trivia",
                            "synonyms": ["obscure answers"],
                        },
                        "/packs/multiword/": {
                            "primary": "roblox piano sheets",
                            "synonyms": ["copy and paste", "letter notes"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            cfg = gate.load_config(None, [], keywords_path=kw_file)
            _, findings = gate.scan_site(dist, cfg)
            g6 = [f for f in findings if f.gate == "onpage_tdh_intent"]
            keys = {f.key: f.severity for f in g6}

            # Clean page and ~3.0% multi-word phrase page (pianoblox benchmark) have zero Gate 6 findings
            self.assertFalse(any(f.target == "/packs/movies/" for f in g6))
            self.assertFalse(any(f.target == "/packs/multiword/" for f in g6))
            # Drift page triggers multi_h1 RED, body_missing_pk RED, missing_synonyms YELLOW by default
            self.assertEqual(keys.get("onpage_tdh_intent:multi_h1:/packs/drift/"), "RED")
            self.assertEqual(keys.get("onpage_tdh_intent:body_missing_pk:/packs/drift/"), "RED")
            self.assertEqual(keys.get("onpage_tdh_intent:missing_synonyms:/packs/drift/"), "YELLOW")
            # Elevated density page emits reference-only YELLOW by default (no RED pk_stuffing)
            self.assertEqual(keys.get("onpage_tdh_intent:pk_density_high:/packs/stuffed/"), "YELLOW")
            self.assertNotIn("onpage_tdh_intent:pk_stuffing:/packs/stuffed/", keys)

            # Opt-in strict_keyword_density restores RED severity above 5.0%
            strict_dens_cfg = dict(cfg, strict_keyword_density=True)
            _, strict_dens_findings = gate.scan_site(dist, strict_dens_cfg)
            strict_dens_keys = {f.key: f.severity for f in strict_dens_findings if f.gate == "onpage_tdh_intent"}
            self.assertEqual(strict_dens_keys.get("onpage_tdh_intent:pk_stuffing:/packs/stuffed/"), "RED")

            # Opt-in strict_synonyms restores RED severity for missing synonyms
            strict_cfg = dict(cfg, strict_synonyms=True)
            _, strict_findings = gate.scan_site(dist, strict_cfg)
            strict_keys = {f.key: f.severity for f in strict_findings if f.gate == "onpage_tdh_intent"}
            self.assertEqual(strict_keys.get("onpage_tdh_intent:missing_synonyms:/packs/drift/"), "RED")

            # Auto-discovery in --project mode fails strict exit 1 due to Gate 6 RED
            self.assertEqual(gate.main(["--project", str(project)]), 1)

    def test_sampled_max_pages_skips_orphan_false_positives(self) -> None:
        pages: dict[str, tuple[int, str]] = {
            "/sitemap.xml": (
                200,
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>https://sample.example/</loc></url>"
                "<url><loc>https://sample.example/page-a/</loc></url>"
                "<url><loc>https://sample.example/page-b/</loc></url>"
                "</urlset>",
            ),
            "/": (
                200,
                f"""<!doctype html><html><head><title>Sample Home</title>
                <meta name="description" content="Sample home page with clean metadata and concise tool description for testing." />
                <link rel="canonical" href="https://sample.example/" /></head>
                <body><main><h1>Sample Home</h1><canvas></canvas>
                <p>{_unique_words("home", 120)}</p></main></body></html>""",
            ),
            # /page-a/ is only linked from /page-b/ (which is outside max_pages=2)
            "/page-a/": (
                200,
                f"""<!doctype html><html><head><title>Page Alpha Sheet</title>
                <meta name="description" content="Play Page Alpha Sheet online with our interactive tool and concise performance guide." />
                <link rel="canonical" href="https://sample.example/page-a/" /></head>
                <body><main><h1>Page Alpha Sheet</h1><canvas></canvas>
                <p>{_unique_words("alpha", 120)}</p></main></body></html>""",
            ),
            "/page-b/": (
                200,
                f"""<!doctype html><html><head><title>Page Beta Sheet</title>
                <meta name="description" content="Play Page Beta Sheet online with our interactive tool and concise performance guide." />
                <link rel="canonical" href="https://sample.example/page-b/" /></head>
                <body><main><h1>Page Beta Sheet</h1><canvas></canvas>
                <p>{_unique_words("beta", 120)}</p><a href="/page-a/">Alpha</a></main></body></html>""",
            ),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                entry = pages.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, body = entry
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/xml" if self.path.endswith(".xml") else "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            # Truncated sample (max_pages=2 < 3 sitemap URLs): skips orphan check
            _, sampled_findings = gate.scan_live_site(base_url, dict(gate.DEFAULT_CONFIG), max_pages=2, no_proxy=True)
            self.assertFalse(any(f.key.startswith("index_hygiene:orphan:") for f in sampled_findings))

            # Full scan (max_pages=3 == 3 sitemap URLs): /page-b/ is truly unlinked -> RED orphan
            _, full_findings = gate.scan_live_site(base_url, dict(gate.DEFAULT_CONFIG), max_pages=3, no_proxy=True)
            orphan_keys = {f.key for f in full_findings if f.key.startswith("index_hygiene:orphan:")}
            self.assertEqual(orphan_keys, {"index_hygiene:orphan:/page-b/"})
        finally:
            server.shutdown()
            server.server_close()

    def test_ai_snippet_eligibility_meta_data_nosnippet_and_x_robots_tag(self) -> None:
        pages: dict[str, tuple[int, str, list[str]]] = {
            "/sitemap.xml": (
                200,
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<url><loc>https://ai.example/</loc></url>"
                "<url><loc>https://ai.example/meta-nosnippet/</loc></url>"
                "<url><loc>https://ai.example/max-zero/</loc></url>"
                "<url><loc>https://ai.example/main-nosnippet/</loc></url>"
                "<url><loc>https://ai.example/hdr-noindex/</loc></url>"
                "<url><loc>https://ai.example/hdr-nosnippet/</loc></url>"
                "<url><loc>https://ai.example/allowed-otherbot/</loc></url>"
                "</urlset>",
                [],
            ),
            "/robots.txt": (
                200,
                "User-agent: Google-Extended\nDisallow: /\n\nUser-agent: *\nAllow: /\n",
                [],
            ),
            "/": (
                200,
                f"""<!doctype html><html><head><title>AI Eligible Home Page</title>
                <meta name="robots" content="index, follow, max-snippet:-1">
                <link rel="canonical" href="https://ai.example/" /></head>
                <body><main><h1>AI Eligible Home</h1><canvas></canvas>
                <span data-nosnippet>Cookie notice</span>
                <p>{_unique_words("aihome", 120)}</p>
                <a href="/meta-nosnippet/">A</a><a href="/max-zero/">B</a>
                <a href="/main-nosnippet/">C</a><a href="/hdr-noindex/">D</a>
                <a href="/hdr-nosnippet/">E</a><a href="/allowed-otherbot/">F</a>
                </main></body></html>""",
                [],
            ),
            "/meta-nosnippet/": (
                200,
                f"""<!doctype html><html><head><title>Meta Nosnippet Page</title>
                <meta name="robots" content="index, nosnippet">
                <link rel="canonical" href="https://ai.example/meta-nosnippet/" /></head>
                <body><main><h1>Meta Nosnippet</h1><article><p>{_unique_words("mns", 400)}</p></article>
                </main></body></html>""",
                [],
            ),
            "/max-zero/": (
                200,
                f"""<!doctype html><html><head><title>Max Snippet Zero Page</title>
                <meta name="googlebot" content="max-snippet: 0">
                <link rel="canonical" href="https://ai.example/max-zero/" /></head>
                <body><main><h1>Max Zero</h1><article><p>{_unique_words("mzero", 400)}</p></article>
                </main></body></html>""",
                [],
            ),
            "/main-nosnippet/": (
                200,
                f"""<!doctype html><html><head><title>Main Container Data Nosnippet</title>
                <link rel="canonical" href="https://ai.example/main-nosnippet/" /></head>
                <body><main data-nosnippet><h1>Main Data Nosnippet</h1>
                <article><p>{_unique_words("mainns", 400)}</p></article>
                </main></body></html>""",
                [],
            ),
            "/hdr-noindex/": (
                200,
                f"""<!doctype html><html><head><title>Header Noindex Page</title>
                <link rel="canonical" href="https://ai.example/hdr-noindex/" /></head>
                <body><main><h1>Header Noindex</h1><article><p>{_unique_words("hni", 400)}</p></article>
                </main></body></html>""",
                ["noindex, nofollow"],
            ),
            "/hdr-nosnippet/": (
                200,
                f"""<!doctype html><html><head><title>Header Nosnippet Page</title>
                <link rel="canonical" href="https://ai.example/hdr-nosnippet/" /></head>
                <body><main><h1>Header Nosnippet</h1><article><p>{_unique_words("hns", 400)}</p></article>
                </main></body></html>""",
                ["googlebot: max-snippet:0"],
            ),
            "/allowed-otherbot/": (
                200,
                f"""<!doctype html><html><head><title>Other Bot Directives Ignored</title>
                <meta name="robots" content="max-snippet:160">
                <link rel="canonical" href="https://ai.example/allowed-otherbot/" /></head>
                <body><main><h1>Other Bot Clean</h1><article><p>{_unique_words("other", 400)}</p></article>
                </main></body></html>""",
                ["google-extended: noindex", "bingbot: nosnippet"],
            ),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                entry = pages.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, body, x_robots_list = entry
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/xml" if self.path.endswith(".xml") else "text/html")
                for hdr in x_robots_list:
                    self.send_header("X-Robots-Tag", hdr)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            _, findings = gate.scan_live_site(base_url, dict(gate.DEFAULT_CONFIG), no_proxy=True)
            sev_by_key = {f.key: f.severity for f in findings}

            self.assertEqual(sev_by_key.get("index_hygiene:nosnippet:/meta-nosnippet/"), "RED")
            self.assertEqual(sev_by_key.get("index_hygiene:nosnippet:/max-zero/"), "RED")
            self.assertEqual(sev_by_key.get("index_hygiene:main_data_nosnippet:/main-nosnippet/"), "RED")
            self.assertEqual(sev_by_key.get("index_hygiene:sitemap_noindex:/hdr-noindex/"), "RED")
            self.assertEqual(sev_by_key.get("index_hygiene:nosnippet:/hdr-nosnippet/"), "RED")

            # Clean root (with local <span data-nosnippet> and max-snippet:-1) and Google-Extended/bingbot headers pass
            self.assertFalse(any(f.target in ("/", "/allowed-otherbot/") for f in findings))

            # allow_nosnippet_paths whitelist suppresses nosnippet finding on opted-in paths
            cfg_allow = dict(gate.DEFAULT_CONFIG, allow_nosnippet_paths=["/meta-nosnippet/"])
            _, allow_findings = gate.scan_live_site(base_url, cfg_allow, no_proxy=True)
            self.assertNotIn("index_hygiene:nosnippet:/meta-nosnippet/", {f.key for f in allow_findings})
        finally:
            server.shutdown()
            server.server_close()

    def test_robots_txt_crawl_blocking_respects_googlebot_and_ignores_google_extended(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head><title>Robots Test Home</title>
                <link rel="canonical" href="https://r.example/" /></head>
                <body><main><h1>Robots Home</h1><canvas></canvas>
                <p>{_unique_words("rhome", 120)}</p>
                <a href="/guides/scoring/">Scoring</a>
                <a href="/guides/secret/">Secret</a></main></body></html>""",
            )
            for slug in ("scoring", "secret"):
                _write_page(
                    dist,
                    f"guides/{slug}/index.html",
                    f"""<!doctype html><html><head><title>Guide {slug}</title>
                    <link rel="canonical" href="https://r.example/guides/{slug}/" /></head>
                    <body><main><h1>Guide {slug}</h1><article><p>{_unique_words(slug, 400)}</p></article>
                    <a href="/">Home</a></main></body></html>""",
                )
            _write_sitemap(
                dist,
                [
                    "https://r.example/",
                    "https://r.example/guides/scoring/",
                    "https://r.example/guides/secret/",
                ],
            )

            # 1. Blocking Google-Extended only does NOT block Google Search / AI Overviews
            (dist / "robots.txt").write_text("User-agent: Google-Extended\nDisallow: /\n", encoding="utf-8")
            _, f_ext = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            self.assertFalse(any("robots_blocked" in f.key for f in f_ext))

            # 2. Longest-match Allow overrides Disallow; /guides/secret/ blocked, /guides/scoring/ allowed
            (dist / "robots.txt").write_text(
                "User-agent: *\nDisallow: /guides/\nAllow: /guides/scoring/\n",
                encoding="utf-8",
            )
            _, f_part = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            blocked_keys = {f.key: f.severity for f in f_part if "robots_blocked" in f.key}
            self.assertEqual(blocked_keys, {"index_hygiene:robots_blocked:/guides/secret/": "RED"})

            # 3. Explicit Googlebot group overrides '*' Disallow: /
            (dist / "robots.txt").write_text(
                "User-agent: *\nDisallow: /\n\nUser-agent: Googlebot\nDisallow:\n",
                encoding="utf-8",
            )
            _, f_gb = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            self.assertFalse(any("robots_blocked" in f.key for f in f_gb))

            # 4. Bulk (>5 URLs) Disallow: / collapses into a single sitewide RED finding
            for i in range(4):
                _write_page(
                    dist,
                    f"extra-{i}/index.html",
                    f"""<!doctype html><html><head><title>Extra {i}</title>
                    <link rel="canonical" href="https://r.example/extra-{i}/" /></head>
                    <body><main><h1>Extra {i}</h1><article><p>{_unique_words(f'ex{i}', 400)}</p></article>
                    </main></body></html>""",
                )
            _write_sitemap(
                dist,
                [
                    "https://r.example/",
                    "https://r.example/guides/scoring/",
                    "https://r.example/guides/secret/",
                    *(f"https://r.example/extra-{i}/" for i in range(4)),
                ],
            )
            (dist / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
            _, f_bulk = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            bulk_keys = {f.key: f.severity for f in f_bulk if "robots_blocked" in f.key}
            self.assertEqual(bulk_keys, {"index_hygiene:robots_blocked:sitewide": "RED"})

    def test_csr_empty_tool_shell_no_main_invalid_jsonld_and_img_alt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            # Homepage: valid JSON-LD + decorative images (alt="", aria-hidden) -> clean
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head><title>Tool Suite Home</title>
                <link rel="canonical" href="https://tools.example/" />
                <script type="application/ld+json">{{"@context":"https://schema.org","@type":"WebApplication","name":"Tool Suite"}}</script>
                </head><body><main><h1>Tool Suite</h1><canvas></canvas>
                <img src="/logo.png" alt="Tool Suite Logo">
                <img src="/bg.png" alt="">
                <img src="/icon.svg" aria-hidden="true">
                <p>{_unique_words("home", 120)}</p>
                <a href="/csr-shell/">CSR Shell</a>
                <a href="/thin-tool/">Thin Tool</a>
                <a href="/bad-schema/">Bad Schema</a></main></body></html>""",
            )
            # Page 1: CSR empty tool shell (<40 visible words) + missing <main>
            _write_page(
                dist,
                "csr-shell/index.html",
                """<!doctype html><html><head><title>CSR Shell Tool</title>
                <link rel="canonical" href="https://tools.example/csr-shell/" /></head>
                <body><div><h1>CSR Shell Tool</h1><canvas></canvas><p>Loading game...</p></div></body></html>""",
            )
            # Page 2: Thin tool (40..79 words) + content <img> missing alt
            _write_page(
                dist,
                "thin-tool/index.html",
                f"""<!doctype html><html><head><title>Thin Tool Page</title>
                <link rel="canonical" href="https://tools.example/thin-tool/" /></head>
                <body><main><h1>Thin Tool</h1><canvas></canvas>
                <img src="/screenshot.png">
                <p>{_unique_words("thintool", 55)}</p></main></body></html>""",
            )
            # Page 3: Malformed JSON-LD
            _write_page(
                dist,
                "bad-schema/index.html",
                f"""<!doctype html><html><head><title>Bad Schema Guide</title>
                <link rel="canonical" href="https://tools.example/bad-schema/" />
                <script type="application/ld+json">{{"@context":"https://schema.org", broken}}</script>
                </head><body><main><h1>Bad Schema Guide</h1>
                <article><p>{_unique_words("badschema", 400)}</p></article></main></body></html>""",
            )
            _write_sitemap(
                dist,
                [
                    "https://tools.example/",
                    "https://tools.example/csr-shell/",
                    "https://tools.example/thin-tool/",
                    "https://tools.example/bad-schema/",
                ],
            )

            _, findings = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            sev_by_key = {f.key: f.severity for f in findings}

            # Clean homepage should have zero findings
            self.assertFalse(any(f.target == "/" for f in findings))
            # CSR empty shell -> RED tool_empty_ssr + YELLOW no_main
            self.assertEqual(sev_by_key.get("page_budget:tool_empty_ssr:/csr-shell/"), "RED")
            self.assertEqual(sev_by_key.get("index_hygiene:no_main:/csr-shell/"), "YELLOW")
            # Thin tool -> YELLOW tool_thin + YELLOW img_missing_alt
            self.assertEqual(sev_by_key.get("page_budget:tool_thin:/thin-tool/"), "YELLOW")
            self.assertEqual(sev_by_key.get("index_hygiene:img_missing_alt:/thin-tool/"), "YELLOW")
            # Bad schema -> RED invalid_jsonld
            self.assertEqual(sev_by_key.get("index_hygiene:invalid_jsonld:/bad-schema/"), "RED")

    def test_legal_refunds_disclaimer_and_locale_prefixed_legal_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head><title>Beat Maker Home</title>
                <link rel="canonical" href="https://legal.example/" /></head>
                <body><main><h1>Beat Maker</h1><canvas></canvas>
                <p>{_unique_words("home", 120)}</p>
                <a href="/refunds/">Refunds</a>
                <a href="/disclaimer/">Disclaimer</a>
                <a href="/ja/privacy/">JA Privacy</a>
                <a href="/zh-cn/terms/">ZH Terms</a>
                <a href="/ai/privacy/">AI Guide</a></main></body></html>""",
            )
            # Short legal pages should classify as "legal" (no thin content RED/YELLOW)
            for rel, slug, title in [
                ("refunds/index.html", "/refunds/", "Refund Policy"),
                ("disclaimer/index.html", "/disclaimer/", "Disclaimer Notice"),
                ("ja/privacy/index.html", "/ja/privacy/", "プライバシーポリシー"),
                ("zh-cn/terms/index.html", "/zh-cn/terms/", "服务条款"),
            ]:
                _write_page(
                    dist,
                    rel,
                    f"""<!doctype html><html><head><title>{title}</title>
                    <link rel="canonical" href="https://legal.example{slug}" /></head>
                    <body><main><h1>{title}</h1><p>Short legal text with fifty words {_unique_words('leg', 45)}</p></main></body></html>""",
                )
            # /ai/privacy/ has non-locale prefix "ai" -> must NOT be stripped into legal
            _write_page(
                dist,
                "ai/privacy/index.html",
                f"""<!doctype html><html><head><title>AI Privacy Deep Dive</title>
                <link rel="canonical" href="https://legal.example/ai/privacy/" /></head>
                <body><main><h1>AI Privacy Guide</h1><p>{_unique_words("aipriv", 50)}</p></main></body></html>""",
            )
            _write_sitemap(
                dist,
                [
                    "https://legal.example/",
                    "https://legal.example/refunds/",
                    "https://legal.example/disclaimer/",
                    "https://legal.example/ja/privacy/",
                    "https://legal.example/zh-cn/terms/",
                    "https://legal.example/ai/privacy/",
                ],
            )
            records, findings = gate.scan_site(dist, dict(gate.DEFAULT_CONFIG))
            by_path = {r.path: r.page_type for r in records}
            self.assertEqual(by_path["/refunds/"], "legal")
            self.assertEqual(by_path["/disclaimer/"], "legal")
            self.assertEqual(by_path["/ja/privacy/"], "legal")
            self.assertEqual(by_path["/zh-cn/terms/"], "legal")
            self.assertEqual(by_path["/ai/privacy/"], "content")
            # /refunds/, /disclaimer/, /ja/privacy/, /zh-cn/terms/ must NOT trigger page_budget
            budget_targets = {f.target for f in findings if f.gate == "page_budget"}
            self.assertNotIn("/refunds/", budget_targets)
            self.assertNotIn("/disclaimer/", budget_targets)
            self.assertNotIn("/ja/privacy/", budget_targets)
            self.assertNotIn("/zh-cn/terms/", budget_targets)
            self.assertIn("/ai/privacy/", budget_targets)
            # Single-segment localized homepage /zh/ must NOT be stripped to "/"
            self.assertEqual(gate._strip_locale_prefix("/zh/"), "/zh/")

    def test_ngram_report_preserves_domain_words_and_contiguous_phrases(self) -> None:
        prose = (
            "Make a head bop animation in your browser. "
            "Make a head bop clip with our free online head bop maker from your photos. "
            "Use the free head bop maker to export an MP4 head bop animation video. "
            "Head bop animation edits sync every photo to the beat."
        )
        res = gate.compute_page_ngrams(prose.lower(), top_n=5)
        uni_terms = [x["term"] for x in res["unigrams"]]
        bi_terms = [x["term"] for x in res["bigrams"]]
        tri_terms = [x["term"] for x in res["trigrams"]]

        # Domain words like "free" and "head" must NOT be stripped by GENERIC_STOPWORDS
        self.assertIn("head", uni_terms)
        self.assertIn("bop", uni_terms)
        self.assertIn("free", uni_terms)
        # Pure grammar stopwords must NOT appear as top unigrams
        self.assertNotIn("the", uni_terms)
        self.assertNotIn("into", uni_terms)
        # Contiguous bigrams/trigrams preserved without splicing across stopwords
        self.assertEqual(bi_terms[0], "head bop")
        self.assertNotIn("make head", bi_terms)
        self.assertEqual(tri_terms[0], "head bop animation")
        self.assertIn("make a head", tri_terms)

    def test_cli_ngram_report_markdown_and_json_info_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head><title>Head Bop Animation Maker Free Online</title>
                <meta name="description" content="Make a head bop animation from 1 to 4 photos directly in your browser with free 720p MP4 export and instant Phonk beat sync." />
                <link rel="canonical" href="https://hb.example/" /></head>
                <body><main><h1>Head Bop Animation Maker</h1><h2>Head Bop Generator</h2><p>Upload photos now.</p><canvas></canvas>
                <p>Make a head bop animation with our free browser head bop maker. Head bop animation clips export fast. {_unique_words('studio', 120)}</p>
                </main></body></html>""",
            )
            _write_sitemap(dist, ["https://hb.example/"])

            import io
            from contextlib import redirect_stdout

            buf_md = io.StringIO()
            with redirect_stdout(buf_md):
                rc_md = gate.main(["--dist", str(dist), "--ngram-report", "--ngram-top", "5"])
            self.assertEqual(rc_md, 0)
            md_out = buf_md.getvalue()
            self.assertIn("## N-Gram Focus Report (Diagnostic, INFO)", md_out)
            self.assertIn("`head bop`", md_out)
            self.assertNotIn("generatorupload", md_out)

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_json = gate.main(["--dist", str(dist), "--ngram-report", "--format", "json"])
            self.assertEqual(rc_json, 0)
            data = json.loads(buf_json.getvalue())
            self.assertIn("ngram_report", data)
            self.assertEqual(len(data["ngram_report"]), 1)
            self.assertEqual(data["ngram_report"][0]["path"], "/")

    def test_protect_live_page_exempts_overlong_and_tdh_but_keeps_real_defects_and_blocks_glob_copy_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            # 1) Live ranking tool page: 2,200w prose + long title/desc + protect_live_page=True -> exempt overlong & TDH, still passes when valid
            _write_page(
                dist,
                "index.html",
                f"""<!doctype html><html><head>
                <title>MP3 to MIDI Converter Online Free — Convert Audio to MIDI Instantly Without Uploading Anything</title>
                <meta name="description" content="Convert MP3 to MIDI online for free with our AI-powered client-side converter. Turn any MP3, WAV, or audio file into a MIDI file directly in your browser without uploads or signup required." />
                <link rel="canonical" href="https://live.example/" /></head>
                <body><main><h1>Free MP3 to MIDI Converter</h1><canvas></canvas>
                <p>Use this mp3 to midi converter in your browser. {_unique_words('liveok', 2200)}</p>
                <a href="/broken-live/">Broken</a>
                <a href="/sheet/new-bloated/">Bloated Sheet</a></main></body></html>""",
            )
            # 2) Live ranking page with REAL defects (multi-H1, pseudo-academic heading, missing primary in body) -> MUST still emit RED even with protect_live_page=True
            _write_page(
                dist,
                "broken-live/index.html",
                f"""<!doctype html><html><head>
                <title>Very Long Live Page Title That Exceeds Eighty Five Characters Easily For Testing Purposes Only</title>
                <link rel="canonical" href="https://live.example/broken-live/" /></head>
                <body><main><h1>First Heading</h1><h1>Second Heading</h1>
                <h2>Academic References</h2><canvas></canvas>
                <p>{_unique_words('defect', 120)}</p></main></body></html>""",
            )
            # 3) New pSEO sheet page matching "/sheet/*" wildcard: 2,200w bloat + long title
            # Wildcard protects TDH only — MUST NOT grant protect_copy even if protect_live_page=True is mistakenly set on glob!
            _write_page(
                dist,
                "sheet/new-bloated/index.html",
                f"""<!doctype html><html><head>
                <title>Super Long Song Title Roblox Piano Sheet Music &amp; Song Script (Easy) Extra Suffix That Exceeds 85 Chars</title>
                <meta name="description" content="Play this song easily on Roblox or Virtual Piano! Get the free roblox sheet music with script (100% working copy &amp; paste format) and auto-play script by Artist Name. Difficulty: Easy." />
                <link rel="canonical" href="https://live.example/sheet/new-bloated/" /></head>
                <body><main><h1>New Bloated Song</h1><canvas></canvas>
                <p>{_unique_words('pseobloat', 2200)}</p></main></body></html>""",
            )
            _write_sitemap(
                dist,
                [
                    "https://live.example/",
                    "https://live.example/broken-live/",
                    "https://live.example/sheet/new-bloated/",
                ],
            )
            cfg = dict(gate.DEFAULT_CONFIG)
            cfg["tool_paths"] = ["/", "/broken-live", "/sheet/*"]
            cfg["page_keywords"] = {
                "/": {"primary": "mp3 to midi", "protect_live_page": True},
                "/broken-live": {"primary": "midi to roblox", "protect_live_page": True},
                "/sheet/*": {"protect_live_page": True},
            }
            records, findings = gate.scan_site(dist, cfg)
            sev_by_key = {f.key: f.severity for f in findings}

            # 1) Exact protect_live_page exempts overlong + TDH length/missing-pk
            self.assertNotIn("page_budget:overlong:/", sev_by_key)
            self.assertNotIn("onpage_tdh_intent:title_too_long:/", sev_by_key)
            self.assertNotIn("onpage_tdh_intent:desc_truncate:/", sev_by_key)

            # 2) Real structural/topic defects are NEVER hidden by protect_live_page
            self.assertEqual(sev_by_key.get("onpage_tdh_intent:multi_h1:/broken-live/"), "RED")
            self.assertEqual(sev_by_key.get("onpage_tdh_intent:body_missing_pk:/broken-live/"), "RED")
            self.assertEqual(sev_by_key.get("page_budget:academic:/broken-live/"), "RED")
            self.assertNotIn("onpage_tdh_intent:title_too_long:/broken-live/", sev_by_key)

            # 3) Wildcard "/sheet/*" locks TDH only — NEVER exempts new pSEO copy bloat
            self.assertNotIn("onpage_tdh_intent:title_too_long:/sheet/new-bloated/", sev_by_key)
            self.assertNotIn("onpage_tdh_intent:desc_truncate:/sheet/new-bloated/", sev_by_key)
            self.assertEqual(sev_by_key.get("page_budget:overlong:/sheet/new-bloated/"), "RED")

            # 4) Wildcard rule without primary must not break ngram report
            ngrams = gate.build_ngram_report(records, cfg, top_n=3, max_pages=2)
            self.assertEqual(ngrams[0]["path"], "/")
            self.assertEqual(ngrams[0]["primary_keyword"], "mp3 to midi")


if __name__ == "__main__":
    unittest.main()
