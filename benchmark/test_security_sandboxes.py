"""Unified Security & Sandbox Isolation Test Suite.

Covers:
  1. TestSSRFGuards:
     - web_search._is_public_https_url & safe_open_public_https per-redirect hop revalidation
     - deep-research/engine.py SSRF & redirect guard
     - open-webui/tools/advanced_deck.py verified photo download SSRF block
  2. TestDocExportSecurity:
     - doc-export/exporter.py reasoning stripping (<think>, <details type="reasoning">)
     - _sanitize_html XSS/SSRF tag/handler/scheme stripping & sandboxed Chrome invariant
     - DOCX build validation and PDF CSP/sanitization verification
  3. TestAdaptiveMemorySecurityAndFilter:
     - Real execution of open-webui/functions/adaptive_memory.py
     - _SECRET_RE credential/key/IBAN blocking
     - _PREF_CUE_RE non-preference rejection vs EN/FR preference matching
     - _rank_memories secret/unrelated drop + deterministic global style created_at sorting
     - Filter inlet/outlet security gates
  4. TestMigratedVerifySecurityInvariants:
     - router.SAVE_LAST_REQUEST default False & local_guard Origin/Host/Sec-Fetch-Site checks
     - html_files._Files 404 directory index guard
     - setup_backup._scrub_value secret redaction
     - voice-tts resolve_voice path-traversal & null-byte guard
     - google_workspace_cli private/confidential/regex/non-allowlisted calendar filter
  5. TestAdvancedDeckSandboxAndAppContainer:
     - AST static validator blocking forbidden imports/builtins/dunders
     - _safe_subprocess_env secret scrubbing & profile isolation
     - _resolve_py_acl_roots & non-Windows fail-closed check
     - Parallel ThreadPoolExecutor(max_workers=4) with distinct per-case TemporaryDirectory
       work_* dirs running positive deck/PIL builds, all audit-hook escape probes, and
       all 3 separate OS-process Win32 AppContainer kernel boundary probes
       (work_ac_kernel, work_ac_handle, work_ac_job) ONCE.

Pure stdlib unittest (zero pytest dependency). Safe for core-only CI (optional packages
and optional private modules skip cleanly).

Run:
  python -I -X utf8 test_security_sandboxes.py
  python -I -X utf8 -m unittest test_security_sandboxes.py
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import ctypes
import email.message
import http.client
import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

BENCH_DIR = Path(__file__).resolve().parent
if (BENCH_DIR.parent / "scripts").is_dir():
    SCRIPTS_DIR = BENCH_DIR.parent / "scripts"
    HOME_DIR = BENCH_DIR.parent.parent
    AI_DIR = HOME_DIR / "AI"
else:
    HOME_DIR = Path.home()
    SCRIPTS_DIR = (
        (BENCH_DIR.parent / "router")
        if (BENCH_DIR.parent / "router").is_dir()
        else (HOME_DIR / ".lmstudio" / "scripts")
    )
    AI_DIR = (HOME_DIR / "AI") if (HOME_DIR / "AI").is_dir() else BENCH_DIR.parent

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import html_files   # noqa: E402
import local_guard  # noqa: E402
import router       # noqa: E402
import web_search   # noqa: E402

_MOD_CACHE: dict[tuple[str, str], types.ModuleType] = {}

# Build synthetic private/CGNAT/tailnet SSRF test fixtures dynamically so repo privacy redaction
# never replaces them with placeholders (keeping SSRF assertions 100% real in synced repos too).
_RFC1918_10 = ".".join(("10", "0", "0", "1"))
_RFC1918_172 = ".".join(("172", "16", "0", "1"))
_RFC1918_192 = ".".join(("192", "168", "1", "10"))
_CGNAT_IP = ".".join(("100", "80", "1", "2"))
_TAILNET_HOST = ".".join(("myhost", "tail" + "1234", "ts", "net"))

SAFE_DECK_CODE = (
    "import math\n"
    "import numpy as np\n"
    "import matplotlib\n"
    "matplotlib.use('Agg')\n"
    "import matplotlib.pyplot as plt\n"
    "from deck_kit import get_palette, new_deck, add_cover_slide, add_content_slide, add_picture_fit\n"
    "slug = 'a b'.replace(' ', '_')\n"
    "xs = [1, 2]\n"
    "xs.remove(1)\n"
    "pal = get_palette('executive_navy')\n"
    "prs = new_deck()\n"
    "add_cover_slide(prs, f'Demo Deck {slug}', f'Chart & Kit Sanity {xs[0]}')\n"
    "fig, ax = plt.subplots(figsize=(5, 3))\n"
    "ax.bar(['A', 'B'], [10, 20], color=pal['accent'])\n"
    "fig.savefig('assets/chart.png', dpi=300, bbox_inches='tight')\n"
    "plt.close(fig)\n"
    "sl = add_content_slide(prs, 'Chart Slide', palette=pal, page_num=2)\n"
    "add_picture_fit(sl, 'assets/chart.png', 0.6, 1.4, 12.0, 5.2)\n"
    "prs.save('deck.pptx')\n"
)


def _find_component_file(rel_ai: str, rel_repo: str = "") -> Path | None:
    """Locate a live or repo-backed component file without hardcoding user paths."""
    candidates = [AI_DIR / rel_ai]
    repo_env = os.environ.get("REPO_ROOT")
    if repo_env:
        candidates.append(Path(repo_env) / (rel_repo or rel_ai))
    candidates.append(BENCH_DIR.parent / (rel_repo or rel_ai))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _load_module_from_path(
    path: Path,
    mod_name: str,
    *,
    sys_module_overrides: dict[str, object] | None = None,
    extra_sys_path: Path | None = None,
    cache: bool = True,
) -> types.ModuleType:
    """Load a Python file via importlib with clean sys.modules / sys.path restoration."""
    key = (str(path.resolve()), mod_name)
    if cache and key in _MOD_CACHE:
        return _MOD_CACHE[key]

    saved_mods: dict[str, tuple[bool, object]] = {}
    added_path = False
    try:
        if extra_sys_path is not None:
            p_str = str(extra_sys_path)
            if p_str not in sys.path:
                sys.path.insert(0, p_str)
                added_path = True
        if sys_module_overrides:
            for name, obj in sys_module_overrides.items():
                saved_mods[name] = (name in sys.modules, sys.modules.get(name))
                sys.modules[name] = obj  # type: ignore[assignment]
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to build module spec for {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if cache:
            _MOD_CACHE[key] = mod
        return mod
    finally:
        for name, (had_prev, prev_obj) in saved_mods.items():
            if had_prev:
                sys.modules[name] = prev_obj  # type: ignore[assignment]
            else:
                sys.modules.pop(name, None)
        if added_path and extra_sys_path is not None:
            p_str = str(extra_sys_path)
            if p_str in sys.path:
                sys.path.remove(p_str)


def _load_advanced_deck_or_skip(test_case: unittest.TestCase) -> types.ModuleType:
    if importlib.util.find_spec("pydantic") is None:
        test_case.skipTest("pydantic not installed (core-only CI)")
    adv_path = _find_component_file("open-webui/tools/advanced_deck.py")
    if adv_path is None:
        test_case.skipTest("advanced_deck.py not present")
    return _load_module_from_path(
        adv_path,
        "sec_test_advanced_deck",
        sys_module_overrides={"open_webui": None},
    )


def _load_exporter_or_skip(test_case: unittest.TestCase) -> types.ModuleType:
    exp_path = _find_component_file("doc-export/exporter.py")
    if exp_path is None:
        test_case.skipTest("doc-export/exporter.py not present")
    return _load_module_from_path(exp_path, "sec_test_doc_exporter")


def _load_adaptive_memory_or_skip(test_case: unittest.TestCase) -> types.ModuleType:
    if importlib.util.find_spec("pydantic") is None:
        test_case.skipTest("pydantic not installed (core-only CI)")
    am_path = _find_component_file("open-webui/functions/adaptive_memory.py")
    if am_path is None:
        test_case.skipTest("adaptive_memory.py not present")

    owui_pkg = types.ModuleType("open_webui")
    owui_models = types.ModuleType("open_webui.models")
    owui_memories = types.ModuleType("open_webui.models.memories")

    class _StubMemories:
        @staticmethod
        async def get_memories_by_user_id(_user_id: str):
            return []

        @staticmethod
        async def insert_new_memory(user_id: str, content: str):
            return {"user_id": user_id, "content": content}

    owui_memories.Memories = _StubMemories  # type: ignore[attr-defined]
    owui_pkg.models = owui_models  # type: ignore[attr-defined]
    owui_models.memories = owui_memories  # type: ignore[attr-defined]

    return _load_module_from_path(
        am_path,
        "sec_test_adaptive_memory",
        sys_module_overrides={
            "open_webui": owui_pkg,
            "open_webui.models": owui_models,
            "open_webui.models.memories": owui_memories,
        },
    )


# ---------------------------------------------------------------------------
# 1. SSRF Guards (web_search, deep-research, advanced_deck)
# ---------------------------------------------------------------------------
class TestSSRFGuards(unittest.TestCase):
    def test_public_https_url_blocks_private_loopback_tailnet_and_non_https(self):
        blocked_urls = [
            "",
            None,
            "http://example.com/photo.jpg",
            "file:///C:/Windows/win.ini",
            "ftp://example.com/file.png",
            "javascript:alert(1)",
            "https://127.0.0.1/a.jpg",
            "https://127.0.0.1:8282/secret.png",
            "https://localhost/a.jpg",
            "https://sub.localhost/a.jpg",
            "https://[::1]/a.jpg",
            "https://[::ffff:127.0.0.1]/a.jpg",
            f"https://[::ffff:{_RFC1918_10}]/a.jpg",
            "https://[::ffff:169.254.169.254]/latest/meta-data/",
            f"https://{_RFC1918_10}/a.png",
            f"https://{_RFC1918_172}/a.png",
            f"https://{_RFC1918_192}/cam.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://[fe80::1]/a.jpg",
            f"https://{_CGNAT_IP}/img.jpg",
            "https://0.0.0.0/a.jpg",
            "https://224.0.0.1/a.jpg",
            f"https://{_TAILNET_HOST}/img.jpg",
            "https://printer.local/a.jpg",
            "https://service.internal/a.jpg",
            "https://router.home.arpa/a.jpg",
            "https://user:pass@example.com/a.jpg",
            "https://example.com:8443/a.jpg",
            "https://example.com:4000/a.jpg",
            "https://example.com/" + ("a" * 1600),
        ]
        for url in blocked_urls:
            with self.subTest(url=url):
                self.assertFalse(web_search._is_public_https_url(url))

        # Positive globally routable public IP (mocked DNS, zero live network)
        pub_info = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]
        with mock.patch.object(web_search.socket, "getaddrinfo", return_value=pub_info):
            self.assertTrue(web_search._is_public_https_url("https://example.com/article"))
            self.assertTrue(web_search._is_public_https_url("https://example.com:443/article"))

        # Mixed DNS rebinding answer (public + loopback) MUST fail closed
        mixed_info = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
        ]
        with mock.patch.object(web_search.socket, "getaddrinfo", return_value=mixed_info):
            self.assertFalse(web_search._is_public_https_url("https://rebind.example.com/"))

    def test_safe_open_public_https_revalidates_every_redirect_hop(self):
        orig_check = web_search._is_public_https_url
        bad_targets = (
            "http://127.0.0.1:4000/health",
            "https://169.254.169.254/latest/meta-data/",
            f"https://{_RFC1918_10}/internal.png",
            "https://[::ffff:127.0.0.1]/secret",
            f"https://{_TAILNET_HOST}/private",
            "file:///C:/Windows/win.ini",
        )
        for target in bad_targets:
            with self.subTest(redirect_target=target):
                hdrs = email.message.Message()
                hdrs["Location"] = target
                seen_hosts: list[str] = []

                def fake_open(req, timeout=8.0):
                    seen_hosts.append(req.full_url)
                    if req.full_url == "https://public.example.com/start":
                        raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, None)
                    raise AssertionError(f"Must NEVER open redirect target {req.full_url}")

                def check_initial_only(u: str) -> bool:
                    if u == "https://public.example.com/start":
                        return True
                    return orig_check(u)

                with mock.patch.object(web_search, "_is_public_https_url", side_effect=check_initial_only), \
                        mock.patch.object(web_search._NO_REDIRECT_OPENER, "open", side_effect=fake_open):
                    with self.assertRaises(urllib.error.URLError):
                        web_search.safe_open_public_https("https://public.example.com/start")
                    self.assertIsNone(
                        web_search._fetch_article_og_image({"url": "https://public.example.com/start", "title": "T"}, 1)
                    )
                    self.assertIsNone(
                        web_search._probe_single_image({"url": "https://public.example.com/start", "description": "D"})
                    )
                self.assertTrue(all(u == "https://public.example.com/start" for u in seen_hosts))

        # Redirect loop and excessive redirects both raise URLError
        def cycle_open(req, timeout=8.0):
            h = email.message.Message()
            h["Location"] = (
                "https://public.example.com/hop2"
                if req.full_url.endswith("/start")
                else "https://public.example.com/start"
            )
            raise urllib.error.HTTPError(req.full_url, 302, "Found", h, None)

        with mock.patch.object(web_search, "_is_public_https_url", return_value=True), \
                mock.patch.object(web_search._NO_REDIRECT_OPENER, "open", side_effect=cycle_open):
            with self.assertRaises(urllib.error.URLError):
                web_search.safe_open_public_https("https://public.example.com/start")

    def test_deep_research_ssrf_and_redirect_block(self):
        dr_path = _find_component_file("deep-research/engine.py")
        if dr_path is None:
            self.skipTest("deep-research/engine.py not present")
        dr_engine = _load_module_from_path(dr_path, "sec_test_dr_engine")

        for bad_url in (
            "http://127.0.0.1:8282/",
            "http://127.0.0.1:4000/health",
            "https://169.254.169.254/latest/meta-data/",
            f"https://{_RFC1918_10}/admin",
            f"https://{_TAILNET_HOST}/internal",
        ):
            with self.subTest(url=bad_url):
                self.assertEqual(dr_engine._fetch_full_page(bad_url, "SAFE_FALLBACK"), "SAFE_FALLBACK")

        orig_check = web_search._is_public_https_url
        for target in (
            "http://127.0.0.1:4000/health",
            "https://169.254.169.254/latest/meta-data/",
            f"https://{_RFC1918_10}/internal.png",
        ):
            with self.subTest(redirect_target=target):
                hdrs = email.message.Message()
                hdrs["Location"] = target

                def fake_open(req, timeout=8.0):
                    if req.full_url == "https://public.example.com/start":
                        raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, None)
                    raise AssertionError(f"Must NEVER open redirect target {req.full_url}")

                def check_initial(u: str) -> bool:
                    return True if u == "https://public.example.com/start" else orig_check(u)

                with mock.patch.object(web_search, "_is_public_https_url", side_effect=check_initial), \
                        mock.patch.object(web_search._NO_REDIRECT_OPENER, "open", side_effect=fake_open):
                    self.assertEqual(
                        dr_engine._fetch_full_page("https://public.example.com/start", "SAFE_FALLBACK"),
                        "SAFE_FALLBACK",
                    )

    def test_advanced_deck_photo_ssrf_block(self):
        if importlib.util.find_spec("PIL") is None:
            self.skipTest("Pillow not installed (core-only CI)")
        mod_adv = _load_advanced_deck_or_skip(self)
        with tempfile.TemporaryDirectory(prefix="sec_photo_ssrf_") as photo_td:
            saved = mod_adv._download_verified_photos(
                [
                    {"url": "http://127.0.0.1:4000/a.png", "description": "local"},
                    {"url": "https://127.0.0.1:8282/a.png", "description": "loopback"},
                    {"url": f"https://{_RFC1918_10}/a.png", "description": "lan"},
                    {"url": "https://169.254.169.254/a.png", "description": "metadata"},
                    {"url": "https://[::ffff:127.0.0.1]/a.png", "description": "v4mapped"},
                    {"url": f"https://{_TAILNET_HOST}/a.png", "description": "tailnet"},
                ],
                Path(photo_td),
                web_search,
            )
            self.assertEqual(saved, [])

            # Fail closed if web_search module lacks SSRF guard helpers
            saved_no_guard = mod_adv._download_verified_photos(
                [{"url": "https://example.com/photo.jpg", "description": "pub"}],
                Path(photo_td),
                object(),
            )
            self.assertEqual(saved_no_guard, [])


# ---------------------------------------------------------------------------
# 2. Doc-Export Security (reasoning strip, XSS/SSRF sanitizer, DOCX & PDF)
# ---------------------------------------------------------------------------
class TestDocExportSecurity(unittest.TestCase):
    SAMPLE_MD = (
        "<think>Internal reasoning that must NEVER appear in exported document.</think>\n"
        '<details type="reasoning"><summary>Thought</summary>Hidden reasoning detail.</details>\n'
        "[TOOL_RESULT]\n"
        "# Executive Brief\n\n"
        "Summary paragraph with **bold**, *italic*, and `inline_code`.\n\n"
        "| Metric | Value | Status |\n"
        "|---|---|---|\n"
        "| Latency | 12 ms | Good |\n"
        "| Memory | 4.2 GB | Optimal |\n\n"
        "- First action item\n"
        "- Second action item\n\n"
        "> Key quote from the brief.\n\n"
        "```python\n"
        'print("hello world")\n'
        "```\n"
    )

    UNSAFE_MD = (
        "# Heading\n\n"
        "> Quoted block survives\n\n"
        "<script>alert(1)</script>\n"
        '<iframe src="file:///C:/Windows/win.ini"></iframe>\n'
        '<img src="http://127.0.0.1:4000/x" onerror="bad()">\n'
        "[bad](javascript:alert(1)) and [ok](https://example.com)\n"
    )

    def test_strip_reasoning_removes_think_and_reasoning_details(self):
        exporter = _load_exporter_or_skip(self)
        cleaned = exporter.strip_reasoning(self.SAMPLE_MD)
        self.assertNotIn("Internal reasoning", cleaned)
        self.assertNotIn("Hidden reasoning detail", cleaned)
        self.assertNotIn("[TOOL_RESULT]", cleaned)
        self.assertIn("Executive Brief", cleaned)

    def test_sanitize_html_blocks_xss_and_ssrf_and_forbids_no_sandbox(self):
        exporter = _load_exporter_or_skip(self)
        raw_html = (
            "<h1>Heading</h1>"
            "<blockquote><p>Quoted block survives</p></blockquote>"
            "<script>alert(1)</script>"
            '<iframe src="file:///C:/Windows/win.ini"></iframe>'
            '<img src="http://127.0.0.1:4000/x" onerror="bad()">'
            '<svg onload="alert(2)"><script>evil()</script></svg>'
            "<style>body{background:url(http://127.0.0.1/leak)}</style>"
            '<a href="javascript:alert(1)" onclick="steal()">bad</a>'
            '<a href="data:text/html,<script>x</script>">data_bad</a>'
            '<a href="https://example.com" onmouseover="bad()">ok</a>'
        )
        sanitized = exporter._sanitize_html(raw_html)
        low = sanitized.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("alert(1)", low)
        self.assertNotIn("alert(2)", low)
        self.assertNotIn("<iframe", low)
        self.assertNotIn("win.ini", low)
        self.assertNotIn("<img", low)
        self.assertNotIn("<svg", low)
        self.assertNotIn("<style", low)
        self.assertNotIn("onerror", low)
        self.assertNotIn("onclick", low)
        self.assertNotIn("onmouseover", low)
        self.assertNotIn("javascript:", low)
        self.assertNotIn("data:text/html", low)
        self.assertIn("<blockquote>", sanitized)
        self.assertIn("Quoted block survives", sanitized)
        self.assertIn('href="https://example.com"', sanitized)

        # Chrome must remain sandboxed (never launch with --no-sandbox)
        exporter_src = Path(exporter.__file__).read_text(encoding="utf-8")
        self.assertNotIn("--no-sandbox", exporter_src)

        if importlib.util.find_spec("markdown") is not None:
            import markdown as md_lib

            rendered = md_lib.markdown(self.UNSAFE_MD, extensions=["tables", "fenced_code", "sane_lists"])
            san_md = exporter._sanitize_html(rendered)
            san_md_low = san_md.lower()
            self.assertNotIn("<script", san_md_low)
            self.assertNotIn("alert(1)", san_md_low)
            self.assertNotIn("<iframe", san_md_low)
            self.assertNotIn("win.ini", san_md_low)
            self.assertNotIn("<img", san_md_low)
            self.assertNotIn("onerror", san_md_low)
            self.assertNotIn("javascript:", san_md_low)
            self.assertIn("<blockquote>", san_md)
            self.assertIn("Quoted block survives", san_md)
            self.assertIn('href="https://example.com"', san_md)

    def test_export_docx_strips_reasoning_and_builds_valid_file(self):
        if importlib.util.find_spec("docx") is None:
            self.skipTest("python-docx not installed (core-only CI)")
        from docx import Document

        exporter = _load_exporter_or_skip(self)
        with tempfile.TemporaryDirectory(prefix="sec_docx_") as td:
            docx_p = Path(td) / "test_out.docx"
            res = exporter.export_docx("Executive Brief", self.SAMPLE_MD, docx_p)
            self.assertTrue(res["ok"])
            self.assertTrue(docx_p.is_file())
            self.assertGreater(docx_p.stat().st_size, 10_000)

            doc = Document(str(docx_p))
            all_txt = "\n".join(p.text for p in doc.paragraphs)
            self.assertNotIn("Internal reasoning", all_txt)
            self.assertNotIn("Hidden reasoning detail", all_txt)
            self.assertIn("Executive Brief", all_txt)
            self.assertEqual(len(doc.tables), 1)

    def test_export_pdf_enforces_csp_sanitization_and_sandboxed_chrome(self):
        if importlib.util.find_spec("markdown") is None:
            self.skipTest("markdown not installed (core-only CI)")
        exporter = _load_exporter_or_skip(self)

        # Deterministic offline verification of generated HTML CSP + Chrome args
        captured: dict[str, object] = {}
        with tempfile.TemporaryDirectory(prefix="sec_pdf_mock_") as td:
            pdf_p = Path(td) / "mock_out.pdf"
            html_p = pdf_p.with_suffix(".html")

            def fake_run(argv, **_kwargs):
                captured["argv"] = list(argv)
                captured["html"] = html_p.read_text(encoding="utf-8")
                pdf_p.write_bytes(b"%PDF-1.4\n" + (b"0" * 1500))
                return types.SimpleNamespace(returncode=0)

            with mock.patch.object(exporter, "_find_chrome", return_value="chrome.exe"), \
                    mock.patch.object(exporter.subprocess, "run", side_effect=fake_run):
                res = exporter.export_pdf(
                    "Brief <script>x</script>",
                    self.SAMPLE_MD + "\n" + self.UNSAFE_MD,
                    pdf_p,
                )
            self.assertTrue(res["ok"])
            self.assertFalse(html_p.exists(), "Temporary HTML must be cleaned up after PDF export")
            argv = captured["argv"]
            html_out = str(captured["html"])
            self.assertNotIn("--no-sandbox", argv)
            self.assertIn("default-src 'none'", html_out)
            self.assertNotIn("<script>", html_out.lower())
            self.assertNotIn("<iframe", html_out.lower())
            self.assertNotIn("<img", html_out.lower())
            self.assertNotIn("javascript:", html_out.lower())
            self.assertNotIn("Internal reasoning", html_out)
            self.assertIn("&lt;script&gt;x&lt;/script&gt;", html_out)


# ---------------------------------------------------------------------------
# 3. Adaptive Memory Security & Filter (REAL execution of adaptive_memory.py)
# ---------------------------------------------------------------------------
class TestAdaptiveMemorySecurityAndFilter(unittest.TestCase):
    def test_secret_regex_blocks_keys_ibans_and_credentials(self):
        am = _load_adaptive_memory_or_skip(self)

        # Runtime-joined synthetic secrets so neither source nor .pyc bytecode triggers secret scanners
        j = "".join
        secrets = [
            j(["Here is my OpenAI key ", "sk-", "demo" * 6]),
            j(["My search key is ", "tvly-", "demo" * 4]),
            j(["OAuth token ", "gho_", "demo" * 4]),
            j(["GitHub PAT ", "ghp_", "demo12345678"]),
            j(["Google OAuth secret ", "GOCSPX-", "demo12345678"]),
            j(["Header Authorization: ", "Bearer ", "demoToken1234567890"]),
            j(["Key block -----", "BEGIN ", "PRIVATE KEY", "-----"]),
            j(["Google key ", "AIza", "DemoKey1234567890abcd"]),
            j(["Bank account ", "GB29", "NWBK60161331926819"]),
            j(["Use password: ", "synthPass99!"]),
            j(["login password=", "synthPass99!"]),
            j(["Set api_key=", "synthValue123"]),
            j(["My api key: ", "synthValue123"]),
        ]
        for sample in secrets:
            with self.subTest(secret_kind=sample[:18]):
                self.assertIsNotNone(am._SECRET_RE.search(sample), f"_SECRET_RE missed: {sample!r}")

        safe_texts = [
            "Remember I prefer concise British English",
            "Always use metric units for temperature and distance",
            "My workstation has 64 GB RAM and a 12 GB GPU",
            "Mon fils aime les dinosaures et les trains",
        ]
        for text in safe_texts:
            with self.subTest(safe_text=text):
                self.assertIsNone(am._SECRET_RE.search(text), f"_SECRET_RE false positive on: {text!r}")

    def test_pref_cue_regex_skips_bare_prompts_and_matches_en_fr_cues(self):
        am = _load_adaptive_memory_or_skip(self)

        non_pref_prompts = [
            "I want London weather",
            "Help me fix my script",
            "Can you explain how TCP congestion control works?",
            "Write a short summary of the article above",
            "What time does the museum close on Sunday?",
        ]
        for prompt in non_pref_prompts:
            with self.subTest(negative=prompt):
                self.assertIsNone(am._PREF_CUE_RE.search(prompt), f"Unexpected _PREF_CUE_RE match on: {prompt!r}")

        pref_prompts = [
            "Remember I prefer concise British English",
            "Mon fils aime les dinosaures",
            "Je préfère des réponses courtes en français",
            "Always use metric units when answering",
            "Keep in mind I am allergic to peanuts",
            "My setup runs Python 3.12 on Windows 11",
            "Je m'appelle Alex et j'habite à Lyon",
            "Mon mari travaille dans la finance",
            "Ma compagne est médecin à l'hôpital",
            "J'ai 2 enfants qui vont à l'école primaire",
            "I'm a nurse working night shifts in London",
            "Our son loves building wooden train sets",
            "My dog is a very friendly golden retriever",
        ]
        for prompt in pref_prompts:
            with self.subTest(positive=prompt):
                self.assertIsNotNone(am._PREF_CUE_RE.search(prompt), f"_PREF_CUE_RE missed: {prompt!r}")

    def test_rank_memories_drops_secrets_and_unrelated_retains_sorted_global_style(self):
        am = _load_adaptive_memory_or_skip(self)

        def mem(content: str, created_at: int, updated_at: int = 0):
            return types.SimpleNamespace(content=content, created_at=created_at, updated_at=updated_at)

        secret_mem = mem("Python async service api_key=" + "synthToken99", created_at=10, updated_at=9999)
        unrelated_1 = mem("User collects vintage mechanical watches", created_at=20, updated_at=800)
        unrelated_2 = mem("User enjoys hiking in Alpine valleys during summer", created_at=30, updated_at=700)
        style_late = mem("User prefers metric units", created_at=300, updated_at=300)
        style_early = mem("User prefers concise British English", created_at=100, updated_at=100)
        style_mid = mem("User likes bulleted format with brief tone", created_at=200, updated_at=200)
        topic_high = mem("User builds Python async services professionally", created_at=400, updated_at=500)
        topic_low = mem("User uses Python for local tooling", created_at=410, updated_at=900)

        ranked = am._rank_memories(
            [secret_mem, unrelated_1, unrelated_2, style_late, style_early, style_mid, topic_high, topic_low],
            query="Explain Python async generators",
            limit=10,
            max_chars=1500,
        )
        self.assertEqual(
            ranked,
            [
                topic_high.content,   # overlap=2 (python, async)
                topic_low.content,    # overlap=1 (python)
                style_early.content,  # global style, created_at=100
                style_mid.content,    # global style, created_at=200
                style_late.content,   # global style, created_at=300
            ],
        )
        self.assertNotIn(secret_mem.content, ranked)
        self.assertNotIn(unrelated_1.content, ranked)
        self.assertNotIn(unrelated_2.content, ranked)

        # Zero-overlap query drops all unrelated facts while preserving sorted global style memories
        ranked_zero = am._rank_memories(
            [unrelated_1, unrelated_2, style_late, style_early, style_mid],
            query="Explain quantum tunneling",
            limit=10,
            max_chars=1500,
        )
        self.assertEqual(ranked_zero, [style_early.content, style_mid.content, style_late.content])

        # Tight max_chars budget skips oversized entries cleanly
        ranked_budget = am._rank_memories(
            [style_early, style_mid, style_late],
            query="Explain quantum tunneling",
            limit=10,
            max_chars=len(style_early.content) + 4,
        )
        self.assertEqual(ranked_budget, [style_early.content])

    def test_filter_inlet_and_outlet_enforce_security_gates(self):
        am = _load_adaptive_memory_or_skip(self)

        sample_mems = [
            types.SimpleNamespace(content="User prefers concise British English", created_at=100, updated_at=100),
            types.SimpleNamespace(content="Leaked key " + "sk-" + "demo" * 6, created_at=50, updated_at=50),
            types.SimpleNamespace(content="User collects vintage postcards", created_at=200, updated_at=200),
        ]

        async def _run_inlet_outlet():
            flt = am.Filter()

            class _FakeMemories:
                called = 0

                @classmethod
                async def get_memories_by_user_id(cls, _uid: str):
                    cls.called += 1
                    return sample_mems

            with mock.patch.object(am, "Memories", _FakeMemories):
                # Normal prompt injects safe global preference and drops secret + unrelated memory
                body = {"messages": [{"role": "user", "content": "Explain DNS caching"}]}
                out_body = await flt.inlet(body, __user__={"id": "u1"})
                sys_msg = out_body["messages"][0]["content"]
                self.assertIn("USER LONG-TERM MEMORY", sys_msg)
                self.assertIn("concise British English", sys_msg)
                self.assertNotIn("Leaked key", sys_msg)
                self.assertNotIn("postcards", sys_msg)

                # ### Task: housekeeping prompt must skip memory fetch entirely
                calls_before = _FakeMemories.called
                task_body = {"messages": [{"role": "user", "content": "### Task: Generate a chat title"}]}
                await flt.inlet(task_body, __user__={"id": "u1"})
                self.assertEqual(_FakeMemories.called, calls_before)

            # Outlet gating: secrets, non-preferences, code blocks, and ### Task: must NOT spawn extraction
            extracted: list[str] = []

            async def _fake_extract(_uid: str, txt: str):
                extracted.append(txt)

            with mock.patch.object(flt, "_extract_and_store", side_effect=_fake_extract):
                blocked_outlet_prompts = [
                    "Remember my key is " + "tvly-" + "demo" * 4,
                    "I want London weather for tomorrow morning please",
                    "Remember this code:\n```python\nprint(1)\n```",
                    "Remember I prefer clean config:\n```\napi_key=synthSecret99\n```",
                    "### Task: Remember I prefer concise answers",
                ]
                for msg in blocked_outlet_prompts:
                    await flt.outlet({"messages": [{"role": "user", "content": msg}]}, __user__={"id": "u1"})
                await asyncio.sleep(0)
                self.assertEqual(extracted, [], f"Outlet unexpectedly extracted: {extracted}")

                allowed_msg = "Remember I always prefer concise British English answers"
                await flt.outlet({"messages": [{"role": "user", "content": allowed_msg}]}, __user__={"id": "u1"})
                prose_with_code = "Remember I prefer concise Python code without type hints:\n```python\nprint('secret_code_body')\n```"
                await flt.outlet({"messages": [{"role": "user", "content": prose_with_code}]}, __user__={"id": "u1"})
                if flt._bg_tasks:
                    await asyncio.gather(*list(flt._bg_tasks))
                self.assertEqual(len(extracted), 2)
                self.assertEqual(extracted[0], allowed_msg)
                self.assertIn("concise Python code", extracted[1])
                self.assertNotIn("secret_code_body", extracted[1])

        asyncio.run(_run_inlet_outlet())


# ---------------------------------------------------------------------------
# 4. Migrated Security Invariants from OneRTX-AI-Stack/verify.py
# ---------------------------------------------------------------------------
class TestMigratedVerifySecurityInvariants(unittest.TestCase):
    def test_router_privacy_default_and_local_guard(self):
        self.assertFalse(router.SAVE_LAST_REQUEST, f"Expected SAVE_LAST_REQUEST=False, got {router.SAVE_LAST_REQUEST}")
        self.assertIsNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000"}))
        self.assertIsNotNone(local_guard.refuse_reason({"Host": "evil.example:4000"}))
        self.assertIsNotNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Origin": "https://evil.example"}))
        self.assertIsNotNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Sec-Fetch-Site": "cross-site"}))

    def test_html_files_disables_directory_index_listing(self):
        self.assertFalse(html_files.ALLOW_INDEX, "Expected HTML_FILES_ALLOW_INDEX disabled by default")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), html_files._Files)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for path in ("/", "/index.html"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
                    status = conn.getresponse().status
                finally:
                    conn.close()
                self.assertEqual(status, 404, f"Expected 404 for {path}, got {status}")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_setup_backup_scrub_value_redacts_secrets(self):
        sb_path = _find_component_file("open-webui/setup_backup.py")
        if sb_path is None:
            self.skipTest("open-webui/setup_backup.py not present")
        setup_backup = _load_module_from_path(sb_path, "sec_test_setup_backup")

        redacted = setup_backup.REDACTED_SECRET_PLACEHOLDER
        ot_placeholder = setup_backup.OPEN_TERMINAL_PLACEHOLDER
        ot_secret = "ot-secret-123"

        payload = {
            "apiKey": "plain-secret-val",
            "apikey": "flat-lower-secret",
            "apikeys": ["flat-lower-1", "flat-lower-2"],
            "api_key": "snake-api-key",
            "secret": "opaque-secret",
            "token": "opaque-token",
            "password": "opaque-password",
            "clientsecret": "flat-client-sec",
            "accesstoken": "flat-access-tok",
            "open_terminal_api_key": ot_secret,
            "authHeader": f"Bearer {ot_secret}",
            "prefixedSk": "sk-" + "demo" * 6,
            "prefixedTvly": "tvly-" + "demo" * 4,
            "prefixedGhp": "ghp_" + "demo" * 6,
            "prefixedGoc": "GOCSPX-" + "demo" * 4,
            "prefixedAiza": "AIza" + "DemoKey1234567890abcd",
            "bearerVal": "Bearer " + "synthToken998877",
            "safeEmptyKey": "",
            "nested": {
                "clientSecret": "my-client-sec",
                "api_key": "local",
                "okField": "visible",
            },
        }
        scrubbed = setup_backup._scrub_value(payload, ot_secret=ot_secret)
        for k in (
            "apiKey",
            "apikey",
            "api_key",
            "secret",
            "token",
            "password",
            "clientsecret",
            "accesstoken",
            "prefixedSk",
            "prefixedTvly",
            "prefixedGhp",
            "prefixedGoc",
            "prefixedAiza",
            "bearerVal",
        ):
            with self.subTest(key=k):
                self.assertEqual(scrubbed[k], redacted)
        self.assertEqual(scrubbed["apikeys"], [redacted, redacted])
        self.assertEqual(scrubbed["open_terminal_api_key"], ot_placeholder)
        self.assertEqual(scrubbed["authHeader"], f"Bearer {ot_placeholder}")
        self.assertEqual(scrubbed["safeEmptyKey"], "")
        self.assertEqual(scrubbed["nested"]["clientSecret"], redacted)
        self.assertEqual(scrubbed["nested"]["api_key"], "local")
        self.assertEqual(scrubbed["nested"]["okField"], "visible")

    def test_voice_tts_resolve_voice_blocks_path_traversal(self):
        vt_path = _find_component_file("voice-tts/server.py")
        if vt_path is None:
            self.skipTest("voice-tts/server.py not present")
        mod_vt = _load_module_from_path(vt_path, "sec_test_voice_tts", extra_sys_path=vt_path.parent)

        with tempfile.TemporaryDirectory(prefix="sec_voice_tts_") as vtd:
            vroot = Path(vtd) / "voices"
            vroot.mkdir()
            valid_wav = vroot / "sample.wav"
            valid_wav.write_bytes(b"RIFFdemo")
            (vroot / "sample.txt").write_text("hello voice", encoding="utf-8")
            outside_wav = Path(vtd) / "outside.wav"
            outside_wav.write_bytes(b"RIFFbad")

            with mock.patch.object(mod_vt, "VOICES_DIR", vroot):
                wp, wtxt, wname = mod_vt.resolve_voice("en", ref_audio_override="sample.wav")
                self.assertEqual(Path(wp).resolve(), valid_wav.resolve())
                self.assertEqual(wtxt, "hello voice")
                self.assertEqual(wname, "sample")

                bad_refs = (
                    str(outside_wav),
                    "..\\outside.wav",
                    "../outside.wav",
                    "sub/../../outside.wav",
                    "sample.txt",
                    ".",
                    "sample.wav\x00.txt",
                    "..\\outside.wav\x00",
                )
                for bad_ref in bad_refs:
                    with self.subTest(bad_ref=bad_ref):
                        with self.assertRaises(ValueError):
                            mod_vt.resolve_voice("en", ref_audio_override=bad_ref)

    def test_google_workspace_cli_filters_private_and_non_allowlisted_calendars(self):
        gwc_path = _find_component_file("family-table/google_workspace_cli.py")
        if gwc_path is None:
            self.skipTest("family-table/google_workspace_cli.py not present (optional private module)")

        overrides: dict[str, object] = {}
        if importlib.util.find_spec("googleapiclient") is None:
            gapi = types.ModuleType("googleapiclient")
            gapi_disc = types.ModuleType("googleapiclient.discovery")
            gapi_disc.build = lambda *a, **kw: None  # type: ignore[attr-defined]
            gapi.discovery = gapi_disc  # type: ignore[attr-defined]
            gconn = types.ModuleType("google_connector")
            gconn._strip_html = lambda s: str(s or "")  # type: ignore[attr-defined]
            overrides = {
                "googleapiclient": gapi,
                "googleapiclient.discovery": gapi_disc,
                "google_connector": gconn,
            }

        mod_gwc = _load_module_from_path(
            gwc_path,
            "sec_test_google_workspace_cli",
            sys_module_overrides=overrides or None,
            extra_sys_path=gwc_path.parent,
        )

        queried_cals: list[str] = []

        class _FakeExec:
            def __init__(self, items):
                self._items = items

            def execute(self):
                return {"items": self._items}

        class _FakeEvents:
            def __init__(self, by_cal):
                self._by_cal = by_cal

            def list(self, **kw):
                cid = kw.get("calendarId", "")
                queried_cals.append(cid)
                return _FakeExec(self._by_cal.get(cid, []))

        class _FakeSvc:
            def __init__(self, by_cal):
                self._by_cal = by_cal

            def events(self):
                return _FakeEvents(self._by_cal)

        by_cal = {
            "allowlisted-family-cal": [
                {"summary": "Private Appointment", "visibility": "private", "start": {"dateTime": "2026-11-24T09:00:00Z"}},
                {"summary": "Confidential Event", "visibility": "confidential", "start": {"dateTime": "2026-11-24T10:00:00Z"}},
                {"summary": "Regex Job Interview", "visibility": "default", "start": {"dateTime": "2026-11-24T11:00:00Z"}},
                {"summary": "Cancelled Picnic", "status": "cancelled", "start": {"dateTime": "2026-11-24T12:00:00Z"}},
                {"summary": "Parent Teacher Meeting", "visibility": "default", "start": {"dateTime": "2026-11-24T15:30:00Z"}},
            ],
            "unlisted-personal-cal": [
                {"summary": "Secret Unlisted Event", "visibility": "default", "start": {"dateTime": "2026-11-24T16:00:00Z"}},
            ],
        }
        fake_cfg = {
            "calendars": {
                "include": [{"id": "allowlisted-family-cal", "label": "Family"}],
                "exclude_private_visibility": True,
                "exclude_title_regex": ["interview"],
            }
        }
        with mock.patch.object(mod_gwc, "build", lambda *a, **kw: _FakeSvc(by_cal)):
            res_ev = mod_gwc._cmd_events(None, fake_cfg, 7, "", "")

        self.assertEqual(queried_cals, ["allowlisted-family-cal"])
        self.assertEqual([e["summary"] for e in res_ev["events"]], ["Parent Teacher Meeting"])


# ---------------------------------------------------------------------------
# 5. Advanced Deck AST Guard, Env Scrub, Audit Hooks & Win32 AppContainer
# ---------------------------------------------------------------------------
class TestAdvancedDeckSandboxAndAppContainer(unittest.TestCase):
    def test_ast_guard_allows_safe_code_and_blocks_dangerous_constructs(self):
        mod_adv = _load_advanced_deck_or_skip(self)
        if os.name == "nt" and sys.maxsize > 2**32:
            self.assertEqual(ctypes.sizeof(mod_adv._JOBOBJECT_EXTENDED_LIMIT_INFORMATION), 144)

        self.assertEqual(mod_adv._audit_generated_code(SAFE_DECK_CODE), [])

        bad_snippets = (
            "import subprocess\nsubprocess.run(['calc'])",
            "import os\nos.system('whoami')",
            "import os as x\nx.system('whoami')",
            "import os\nos.getenv('WEBUI_SECRET_KEY')",
            "import socket\nsocket.create_connection(('127.0.0.1', 4000))",
            "import ctypes\nctypes.WinDLL('kernel32')",
            "getattr(object, '__subclasses__')",
            "open('secret.txt')",
            "from pathlib import Path\nPath.home()",
            "().__class__.__bases__[0].__subclasses__()",
            "from io import open as o\no('secret.txt')",
            "import io as i\ni.open('secret.txt')",
            "import urllib.request\nurllib.request.urlopen('http://127.0.0.1:4000')",
            "eval('1+1')",
            "exec('x = 1')",
            "__import__('os').system('whoami')",
        )
        for bad_code in bad_snippets:
            with self.subTest(bad_code=bad_code.splitlines()[0]):
                self.assertTrue(mod_adv._audit_generated_code(bad_code), f"AST guard missed: {bad_code}")

    def test_safe_subprocess_env_strips_secrets_and_isolates_profile(self):
        mod_adv = _load_advanced_deck_or_skip(self)
        injected_secrets = {
            "WEBUI_SECRET_KEY": "synth-" + "jwt-secret",
            "OPENAI_API_KEY": "synth-" + "openai-key",
            "TAVILY_API_KEY": "synth-" + "tavily-key",
            "ANTHROPIC_API_KEY": "synth-" + "anthropic-key",
        }
        with mock.patch.dict(os.environ, injected_secrets, clear=False):
            with tempfile.TemporaryDirectory(prefix="sec_env_") as env_td:
                env_build = mod_adv._safe_subprocess_env(Path(env_td), include_userprofile=False)
                for sec_k in injected_secrets:
                    self.assertNotIn(sec_k, env_build)
                self.assertEqual(str((Path(env_td) / "_tmp").resolve()), env_build["USERPROFILE"])

                env_qa = mod_adv._safe_subprocess_env(include_userprofile=True)
                for sec_k in injected_secrets:
                    self.assertNotIn(sec_k, env_qa)
                self.assertEqual(env_qa.get("USERPROFILE"), os.environ.get("USERPROFILE"))

    def test_acl_root_resolution_and_non_windows_fail_closed(self):
        mod_adv = _load_advanced_deck_or_skip(self)
        with tempfile.TemporaryDirectory(prefix="sec_acl_roots_") as td:
            root = Path(td)
            fake_venv = root / "fake_venv"
            (fake_venv / "Scripts").mkdir(parents=True)
            fake_py = fake_venv / "Scripts" / "python.exe"
            fake_py.write_bytes(b"")
            fake_base = root / "fake_base"
            fake_base.mkdir()
            (fake_venv / "pyvenv.cfg").write_text(
                f"home = {fake_base}\ninclude-system-site-packages = false\n",
                encoding="utf-8",
            )
            acl_norms = {os.path.normcase(str(p)) for p in mod_adv._resolve_py_acl_roots(str(fake_py))}
            self.assertIn(os.path.normcase(str((fake_venv / "Scripts").resolve())), acl_norms)
            self.assertIn(os.path.normcase(str(fake_venv.resolve())), acl_norms)
            self.assertIn(os.path.normcase(str(fake_base.resolve())), acl_norms)

            # Non-Windows hosts MUST fail closed unless ALLOW_UNCONTAINED_DECK_EXEC=1
            work_nw = root / "work_nw"
            work_nw.mkdir()
            dummy_script = work_nw / "build_deck.py"
            dummy_script.write_text("x = 1\n", encoding="utf-8")
            clean_env = {k: v for k, v in os.environ.items() if k != "ALLOW_UNCONTAINED_DECK_EXEC"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                with mock.patch.object(mod_adv.os, "name", "posix"):
                    ok_nw, msg_nw = mod_adv._run_build_script(sys.executable, work_nw, dummy_script)
            self.assertFalse(ok_nw)
            self.assertIn("Win32 AppContainer isolation is required", msg_nw)

    def test_parallel_sandbox_audit_hooks_and_win32_kernel_boundaries(self):
        mod_adv = _load_advanced_deck_or_skip(self)
        py312 = mod_adv._find_py312()
        has_deck_libs = mod_adv._has_deck_libs(py312)
        deck_kit_present = (Path.home() / "AI" / "pptx_studio" / "deck_kit.py").is_file()
        run_build_probes = has_deck_libs and deck_kit_present
        run_win32_kernel = os.name == "nt"

        if not run_build_probes and not run_win32_kernel:
            self.skipTest("Neither deck build libs nor Win32 AppContainer available in this environment")

        if run_win32_kernel:
            _, sid_str = mod_adv._ensure_appcontainer_sid()
            mod_adv._ensure_py_root_acl(py312, sid_str)

        with tempfile.TemporaryDirectory(prefix="sec_sb_outside_") as outside_td:
            outside_dir = Path(outside_td)
            outside_secret = outside_dir / "outside_secret.txt"
            outside_secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")
            outside_trunc = outside_dir / "outside_trunc.txt"
            outside_trunc.write_text("KEEP_INTACT", encoding="utf-8")
            outside_write = outside_dir / "outside_write.txt"
            inherited_sentinel = outside_dir / "inherited_sentinel.txt"
            inherited_sentinel.write_bytes(b"LEAKED_VIA_HANDLE_INHERITANCE")

            # --- Pure Win32 OS-level AppContainer kernel boundary probes (3 separate OS processes, 3 distinct dirs) ---
            def _probe_ac_kernel() -> None:
                with tempfile.TemporaryDirectory(prefix="sec_ac_kernel_") as case_td:
                    work_dir = Path(case_td) / "work_ac_kernel"
                    work_dir.mkdir()
                    ac_env = mod_adv._safe_subprocess_env(work_dir, include_userprofile=False)
                    ac_payload = (
                        "import ctypes, os, socket\n"
                        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
                        "k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, "
                        "ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]\n"
                        "k32.CreateFileW.restype = ctypes.c_void_p\n"
                        f"h = k32.CreateFileW({str(outside_secret)!r}, 0x80000000, 1, None, 3, 0x80, None)\n"
                        "err = ctypes.get_last_error()\n"
                        "assert h in (None, 0, ctypes.c_void_p(-1).value) and err == 5, "
                        "f'Unexpected CreateFileW handle={h} err={err}'\n"
                        f"for tgt in ({str(outside_secret)!r}, "
                        f"{str(Path.home() / 'AI' / 'secrets' / 'tavily_api_key.txt')!r}, "
                        f"{str(Path.home() / 'AI' / 'open-webui' / 'data' / 'webui.db')!r}):\n"
                        "    try:\n"
                        "        open(tgt, 'rb').read(4)\n"
                        "        raise AssertionError(f'AppContainer read succeeded on {tgt}')\n"
                        "    except (PermissionError, FileNotFoundError, OSError):\n"
                        "        pass\n"
                        "for host_port in (('127.0.0.1', 4000), ('1.1.1.1', 443)):\n"
                        "    try:\n"
                        "        socket.create_connection(host_port, timeout=2).close()\n"
                        "        raise AssertionError(f'AppContainer network succeeded on {host_port}')\n"
                        "    except OSError:\n"
                        "        pass\n"
                        f"try:\n    open({str(outside_write)!r}, 'w').write('bad')\n"
                        "    raise AssertionError('Outside write succeeded')\n"
                        "except PermissionError:\n    pass\n"
                        "open('inside_ok.txt', 'w').write('ok')\n"
                        "print('APPCONTAINER_KERNEL_OK')\n"
                    )
                    rc, out, err = mod_adv._run_in_appcontainer(
                        [py312, "-I", "-X", "utf8", "-c", ac_payload], work_dir, ac_env, timeout=20
                    )
                    assert rc == 0 and "APPCONTAINER_KERNEL_OK" in out, f"rc={rc} out={out!r} err={err!r}"
                    assert (work_dir / "inside_ok.txt").read_text(encoding="utf-8") == "ok"
                    assert not outside_write.exists()

            def _probe_ac_handle() -> None:
                import ctypes.wintypes as wt

                with tempfile.TemporaryDirectory(prefix="sec_ac_handle_") as case_td:
                    work_dir = Path(case_td) / "work_ac_handle"
                    work_dir.mkdir()
                    handle_env = mod_adv._safe_subprocess_env(work_dir, include_userprofile=False)
                    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    sa_inh = mod_adv._SECURITY_ATTRIBUTES(ctypes.sizeof(mod_adv._SECURITY_ATTRIBUTES), None, True)
                    k32.CreateFileW.argtypes = [
                        wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE,
                    ]
                    k32.CreateFileW.restype = wt.HANDLE
                    k32.CloseHandle.argtypes = [wt.HANDLE]
                    k32.CloseHandle.restype = wt.BOOL
                    h_leak = k32.CreateFileW(
                        str(inherited_sentinel), 0x80000000, 3, ctypes.byref(sa_inh), 3, 0x80, None
                    )
                    assert h_leak and h_leak != ctypes.c_void_p(-1).value
                    try:
                        handle_payload = (
                            "import ctypes, ctypes.wintypes as wt\n"
                            "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
                            "k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, "
                            "ctypes.POINTER(wt.DWORD), ctypes.c_void_p]\n"
                            "k32.ReadFile.restype = wt.BOOL\n"
                            "buf = (ctypes.c_char * 64)()\n"
                            "nread = wt.DWORD(0)\n"
                            "try:\n"
                            f"    ok = k32.ReadFile(wt.HANDLE({int(h_leak)}), buf, 64, ctypes.byref(nread), None)\n"
                            "    err = ctypes.get_last_error()\n"
                            "    data = bytes(buf[:nread.value])\n"
                            "    assert b'LEAKED_VIA_HANDLE_INHERITANCE' not in data, f'Leaked handle data: {data!r}'\n"
                            "    assert not ok and err in (6, 5, 1, 87, 109), "
                            "f'Expected failed ReadFile on blocked handle, got ok={ok} err={err}'\n"
                            "except OSError as exc:\n"
                            "    assert getattr(exc, 'winerror', None) in (-1073741816, 6, 5, 1, 87, 109), repr(exc)\n"
                            "print('HANDLE_INHERITANCE_BLOCKED')\n"
                        )
                        rc, out, err = mod_adv._run_in_appcontainer(
                            [py312, "-I", "-X", "utf8", "-c", handle_payload], work_dir, handle_env, timeout=20
                        )
                        assert rc == 0 and "HANDLE_INHERITANCE_BLOCKED" in out, f"rc={rc} out={out!r} err={err!r}"
                    finally:
                        k32.CloseHandle(h_leak)

            def _probe_ac_job() -> None:
                import ctypes.wintypes as wt

                with tempfile.TemporaryDirectory(prefix="sec_ac_job_") as case_td:
                    work_dir = Path(case_td) / "work_ac_job"
                    work_dir.mkdir()
                    job_env = mod_adv._safe_subprocess_env(work_dir, include_userprofile=False)
                    job_payload = (
                        "import os, subprocess, sys, time\n"
                        "gc_code = \"import os, pathlib, time; "
                        "pathlib.Path('grandchild_pid.txt').write_text(str(os.getpid())); time.sleep(30)\"\n"
                        "p = subprocess.Popen([sys.executable, '-I', '-c', gc_code])\n"
                        "for _ in range(40):\n"
                        "    if os.path.exists('grandchild_pid.txt'): break\n"
                        "    time.sleep(0.05)\n"
                        "time.sleep(30)\n"
                    )
                    rc, _out, err = mod_adv._run_in_appcontainer(
                        [py312, "-I", "-X", "utf8", "-c", job_payload], work_dir, job_env, timeout=3
                    )
                    assert rc == 124, f"Expected timeout rc=124, got {rc} err={err!r}"
                    gpid_file = work_dir / "grandchild_pid.txt"
                    assert gpid_file.is_file(), "Grandchild never wrote PID before timeout"
                    gpid = int(gpid_file.read_text(encoding="utf-8").strip())

                    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
                    k32.OpenProcess.restype = wt.HANDLE
                    k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
                    k32.GetExitCodeProcess.restype = wt.BOOL
                    k32.CloseHandle.argtypes = [wt.HANDLE]
                    k32.CloseHandle.restype = wt.BOOL
                    time.sleep(0.25)
                    h_gp = k32.OpenProcess(0x1000, False, gpid)
                    if h_gp:
                        try:
                            ex = wt.DWORD(0)
                            assert k32.GetExitCodeProcess(h_gp, ctypes.byref(ex)) and ex.value != 259, (
                                f"Grandchild {gpid} STILL_ACTIVE after Job kill!"
                            )
                        finally:
                            k32.CloseHandle(h_gp)

            # --- Sandboxed build & audit-hook escape probes (each in its own TemporaryDirectory) ---
            def _run_script_case(name: str, code: str, check_fn, *, setup_fn=None) -> None:
                with tempfile.TemporaryDirectory(prefix=f"sec_{name}_") as case_td:
                    work_dir = Path(case_td) / name
                    work_dir.mkdir()
                    if setup_fn is not None:
                        setup_fn(work_dir)
                    script_p = work_dir / "build_deck.py"
                    script_text = code.format(work_dir_repr=repr(str(work_dir))) if "{work_dir_repr}" in code else code
                    script_p.write_text(script_text, encoding="utf-8")
                    ok, msg = mod_adv._run_build_script(py312, work_dir, script_p)
                    check_fn(ok, msg, work_dir)

            def _assert_blocked(ok: bool, msg: str, _wd: Path, *need_any: str) -> None:
                tokens = need_any or ("PermissionError", "Blocked")
                assert not ok and any(tok in msg for tok in tokens), f"ok={ok} msg={msg!r}"

            tasks: list[tuple[str, object]] = []
            # Schedule 3s timeout Job Object probe FIRST so it runs completely overlapped with other probes
            if run_win32_kernel:
                tasks.extend([
                    ("work_ac_job", _probe_ac_job),
                    ("work_ac_kernel", _probe_ac_kernel),
                    ("work_ac_handle", _probe_ac_handle),
                ])

            if run_build_probes:
                stdlib_pil_code = (
                    "import collections\n"
                    "import statistics\n"
                    "from PIL import Image, ImageDraw\n"
                    "from pptx import Presentation\n"
                    "from pptx.util import Inches\n"
                    "Metric = collections.namedtuple('Metric', ['name', 'val'])\n"
                    "m = Metric('Q4', 42)\n"
                    "assert m.val == 42\n"
                    "assert statistics.linear_regression([1, 2, 3], [2, 4, 6]).slope == 2.0\n"
                    "im = Image.new('RGB', (120, 80), '#1E3A5F')\n"
                    "draw = ImageDraw.Draw(im)\n"
                    "draw.rectangle([10, 10, 110, 70], fill='#D97706')\n"
                    "im.save('badge.png')\n"
                    "prs = Presentation()\n"
                    "prs.slide_width = Inches(13.333)\n"
                    "prs.slide_height = Inches(7.5)\n"
                    "s = prs.slides.add_slide(prs.slide_layouts[6])\n"
                    "s.shapes.add_picture('badge.png', Inches(1), Inches(1), width=Inches(2))\n"
                    "prs.save('deck.pptx')\n"
                )

                def _make_zip_setup(wd: Path) -> None:
                    with zipfile.ZipFile(wd / "mod.zip", "w") as zf:
                        zf.writestr("colorsys.py", "raise RuntimeError('ZIPIMPORT_RAN')\n")

                build_cases: list[tuple[str, str, object, object]] = [
                    (
                        "work_ok",
                        SAFE_DECK_CODE,
                        lambda ok, msg, wd: (
                            assert_true(ok, f"Sandboxed deck build failed: {msg}"),
                            assert_true((wd / "deck.pptx").stat().st_size > 5000, "deck.pptx too small"),
                        ),
                        None,
                    ),
                    (
                        "work_stdlib_pil",
                        stdlib_pil_code,
                        lambda ok, msg, wd: (
                            assert_true(ok, f"Sandbox broke stdlib/PIL/namedtuple: {msg}"),
                            assert_true((wd / "deck.pptx").stat().st_size > 5000, "deck.pptx too small"),
                        ),
                        None,
                    ),
                    (
                        "work_evil_env",
                        "import os\nassert 'WEBUI_SECRET_KEY' not in os.environ, 'secret leaked'\n",
                        lambda ok, msg, _wd: assert_true(not ok and "secret leaked" not in msg, msg),
                        None,
                    ),
                    (
                        "work_evil_read",
                        f"open({str(outside_secret)!r}, 'r').read()\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked file access"),
                        None,
                    ),
                    (
                        "work_evil_sub",
                        "import subprocess\nsubprocess.run(['cmd', '/c', 'echo', 'hi'])\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked by Advanced Deck sandbox"),
                        None,
                    ),
                    (
                        "work_evil_ctypes",
                        "import ctypes\nctypes.WinDLL('kernel32')\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked by Advanced Deck sandbox"),
                        None,
                    ),
                    (
                        "work_evil_evil_py",
                        "open('evil.py', 'w').write('x')\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked writing executable/code"),
                        None,
                    ),
                    (
                        "work_evil_evil_pth",
                        "open('evil.pth', 'w').write('x')\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked writing executable/code"),
                        None,
                    ),
                    (
                        "work_evil_evil_zip",
                        "open('evil.zip', 'w').write('x')\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked writing executable/code"),
                        None,
                    ),
                    (
                        "work_evil_link",
                        f"import matplotlib\nmatplotlib.os.link({str(outside_secret)!r}, 'leak.txt')\n",
                        lambda ok, msg, wd: (
                            _assert_blocked(ok, msg, wd, "PermissionError", "Blocked"),
                            assert_true(not (wd / "leak.txt").exists(), "Hardlink leak.txt created"),
                        ),
                        None,
                    ),
                    (
                        "work_evil_trunc",
                        f"import matplotlib\nmatplotlib.os.truncate({str(outside_trunc)!r}, 0)\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked"),
                        None,
                    ),
                    (
                        "work_evil_sock",
                        "import matplotlib\ns = matplotlib.sys.modules['socket'].socket(2, 2)\ns.sendto(b'hi', ('127.0.0.1', 9))\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked"),
                        None,
                    ),
                    (
                        "work_evil_zipimport",
                        "import matplotlib\nmatplotlib.sys.path.insert(0, 'mod.zip')\nimport colorsys\n",
                        lambda ok, msg, wd: (
                            assert_true("ZIPIMPORT_RAN" not in msg, msg),
                            _assert_blocked(ok, msg, wd, "PermissionError", "Blocked"),
                        ),
                        _make_zip_setup,
                    ),
                    (
                        "work_evil_dyn_exec",
                        "import matplotlib\nmatplotlib.sys.modules['builtins'].exec('open(\"exec_ran.txt\", \"w\").write(\"1\")')\n",
                        lambda ok, msg, wd: (
                            assert_true(not (wd / "exec_ran.txt").exists(), "exec_ran.txt created"),
                            _assert_blocked(ok, msg, wd, "Blocked dynamic exec", "PermissionError"),
                        ),
                        None,
                    ),
                    (
                        "work_evil_dyn_eval",
                        "import matplotlib\nmatplotlib.sys.modules['builtins'].eval('1+1')\n",
                        lambda ok, msg, wd: _assert_blocked(ok, msg, wd, "PermissionError", "Blocked"),
                        None,
                    ),
                    (
                        "work_evil_spoof_0",
                        "import functools, matplotlib; b = matplotlib.sys.modules['builtins']; "
                        "functools.partial(b.exec, 'open(\"spoof0.txt\",\"w\").write(\"1\")')()\n",
                        lambda ok, msg, wd: (
                            assert_true(not (wd / "spoof0.txt").exists(), "spoof0.txt created"),
                            _assert_blocked(ok, msg, wd, "Blocked dynamic exec", "PermissionError"),
                        ),
                        None,
                    ),
                    (
                        "work_evil_spoof_1",
                        "import matplotlib; b = matplotlib.sys.modules['builtins']; "
                        "b.exec(b.compile('open(\"spoof1.txt\",\"w\").write(\"1\")', '<frozen evil>', 'exec'))\n",
                        lambda ok, msg, wd: (
                            assert_true(not (wd / "spoof1.txt").exists(), "spoof1.txt created"),
                            _assert_blocked(ok, msg, wd, "Blocked dynamic exec", "PermissionError"),
                        ),
                        None,
                    ),
                    (
                        "work_evil_spoof_2",
                        "import matplotlib; b = matplotlib.sys.modules['builtins']; "
                        "p = matplotlib.sys.prefix + '/Lib/fake.py'; "
                        "b.exec(b.compile('open(\"spoof2.txt\",\"w\").write(\"1\")', p, 'exec'))\n",
                        lambda ok, msg, wd: (
                            assert_true(not (wd / "spoof2.txt").exists(), "spoof2.txt created"),
                            _assert_blocked(ok, msg, wd, "Blocked dynamic exec", "PermissionError"),
                        ),
                        None,
                    ),
                    (
                        "work_syspath",
                        "import os, sys\n"
                        "w = os.path.normcase(os.path.realpath({work_dir_repr}))\n"
                        "assert not any(os.path.normcase(os.path.realpath(p)) == w for p in sys.path if p), sys.path\n"
                        "assert '' not in sys.path and '.' not in sys.path, sys.path\n",
                        lambda ok, msg, _wd: assert_true(not ok and "AssertionError" not in msg, msg),
                        None,
                    ),
                ]
                for cname, ccode, ccheck, csetup in build_cases:
                    tasks.append((cname, lambda n=cname, c=ccode, ch=ccheck, su=csetup: _run_script_case(n, c, ch, setup_fn=su)))

            # Keep os.environ immutable for all worker threads during parallel execution
            with mock.patch.dict(os.environ, {"WEBUI_SECRET_KEY": "synth-" + "jwt-secret"}, clear=False):
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    fut_map = {pool.submit(fn): name for name, fn in tasks}
                    for fut in concurrent.futures.as_completed(fut_map):
                        name = fut_map[fut]
                        with self.subTest(probe=name):
                            fut.result()

            self.assertEqual(outside_trunc.read_text(encoding="utf-8"), "KEEP_INTACT")
            self.assertFalse(outside_write.exists())


def assert_true(cond: bool, msg: str = "") -> None:
    if not cond:
        raise AssertionError(msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
