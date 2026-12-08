"""Offline unittest suite for Rich UI cards/SSE, web search recency/SSRF/caching, and photo streaming.

Run standalone: `python -I test_web_and_ui.py`
Or via discovery: `python -I -m unittest discover -s <benchmark_dir> -p "test_*.py"`
"""
from __future__ import annotations

import email.message
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path.home() / ".lmstudio" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import rich_ui     # noqa: E402
import router      # noqa: E402
import web_search  # noqa: E402


class _DummySSEHandler(router.Handler):
    def __init__(self, ua: str = "Python/3.12 aiohttp/3.11.0"):
        self.connection = None
        self._sse_started = False
        self.wfile = io.BytesIO()
        self.headers = {"User-Agent": ua}

    def send_response(self, code, message=None): pass
    def send_header(self, k, v): pass
    def end_headers(self): pass
    def _record(self, entry, body, payload, started, status): pass


class _FakeHTTPConn:
    def __init__(self, raw: bytes, ctype: str = "text/event-stream"):
        self.sock = type("_S", (), {"settimeout": lambda s, _t: None})()
        buf = io.BytesIO(raw)
        self._resp = type("_R", (), {
            "status": 200,
            "getheader": lambda s, n, d=None: ctype if n.lower() == "content-type" else d,
            "getheaders": lambda s: [("Content-Type", ctype)],
            "read1": lambda s, n: buf.read(n),
        })()

    def request(self, *_a, **_kw): pass
    def getresponse(self): return self._resp
    def close(self): pass


class TestRichUIAndSearchContext(unittest.TestCase):
    def test_weather_card_xss_escaping_and_source_favicon_events(self):
        meta = {
            "place": "London, England <script>alert(1)</script>",
            "timezone": "Europe/London", "retrieved_at": "09:45",
            "url": "https://open-meteo.com/en/docs#latitude=51.5&longitude=-0.12",
            "current": {"temp": 8.4, "feels_like": 5.8, "code": 2, "desc": "partly cloudy", "wind_kmh": 14.0},
            "daily": [
                {"date_label": "Thu 19 Nov", "day_short": "Thu", "code": 2, "desc": "partly cloudy", "t_min": 4.0, "t_max": 10.5, "rain_prob": 20, "precip_mm": 0.2, "wind_max": 18.0, "sunrise": "07:25", "sunset": "16:07"},
                {"date_label": "Fri 20 Nov", "day_short": "Fri", "code": 63, "desc": "rain", "t_min": 6.0, "t_max": 12.0, "rain_prob": 80, "precip_mm": 6.4, "wind_max": 28.0, "sunrise": "07:27", "sunset": "16:05"},
            ],
        }
        html_str = rich_ui.build_weather_card_html(meta)
        self.assertNotIn("<script>alert(1)</script>", html_str)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_str)
        self.assertIn("iframe:height", html_str)
        self.assertIn("💧 80%", html_str)

        w_srcs = rich_ui.source_events_for_weather(meta["url"], "London", "Now: 8.4°C")
        self.assertEqual(len(w_srcs), 1)
        self.assertTrue(w_srcs[0]["event"]["data"]["source"]["name"].startswith("https://open-meteo.com"))

        s_evs = rich_ui.source_events_for_search([
            {"title": "UK News Headline", "url": "https://www.bbc.co.uk/news/articles/c123", "content": "Summary.", "published": "2026-11-19T08:00:00Z"},
            {"title": "World Market", "url": "https://www.reuters.com/world/uk/", "content": "Details.", "published": None},
        ])
        d0 = s_evs[0]["event"]["data"]
        self.assertEqual((len(s_evs), d0["source"]["name"], d0["metadata"][0]["name"]), (2, "https://www.bbc.co.uk/news/articles/c123", "UK News Headline"))
        self.assertIn("2026-11-19", d0["document"][0])

    def test_context_block_visual_classifier_and_recency_backstop(self):
        results = [{"title": "Story A", "url": "https://bbc.co.uk/a", "content": "Details A", "published": "Thu, 19 Nov 2026 10:00:00 GMT"}]
        imgs = [
            {"url": "https://ichef.bbci.co.uk/img1.jpg", "description": "Source [1] — Downing Street"},
            {"url": "https://ichef.bbci.co.uk/img2.jpg", "description": "Westminster Bridge"},
        ]
        blk_rich = web_search.context_block("search", results, "latest news 24h", images=imgs, rich_citations=True)
        self.assertTrue("VERIFIED PHOTOS FROM THIS SEARCH" in blk_rich and "photo://1" in blk_rich and "do not append a separate 'Sources' link list" in blk_rich)
        blk_plain = web_search.context_block("search", results, "latest news", images=imgs, rich_citations=False)
        self.assertTrue("https://ichef.bbci.co.uk/img1.jpg" in blk_plain and "end with a short 'Sources' list" in blk_plain)
        blk_slides = web_search.context_block("search", results, "AI news", images=imgs, rich_citations=True, for_slides=True)
        self.assertTrue("(published 2026-11-19)" in blk_slides and "VERIFIED PHOTOS FOR SLIDES" in blk_slides and "photo://1" not in blk_slides)

        for q in ("latest news in the past 24 hours", "exhibitions at Tate Modern this weekend"):
            self.assertTrue(web_search.is_visual_query(q), q)
        for q in ("what is the GBP to EUR exchange rate right now?", "what time does the Science Museum close on Sunday?", "is the Northern line running today?"):
            self.assertFalse(web_search.is_visual_query(q), q)

        self.assertEqual(web_search.infer_search_options("actualité IA de cette semaine"), {"topic": "news", "time_range": "week"})
        self.assertEqual(web_search.infer_search_options("AI news in the last 24h?"), {"topic": "news", "time_range": "day"})
        self.assertEqual(web_search.infer_search_options("History of the Eiffel Tower"), {"topic": "general", "time_range": None})
        self.assertEqual(web_search._format_pub_date("Fri, 20 Nov 2026 05:00:00 GMT"), "2026-11-20")

        ws_src = (SCRIPTS_DIR / "web_search.py").read_text(encoding="utf-8").lower()
        ru_src = (SCRIPTS_DIR / "rich_ui.py").read_text(encoding="utf-8").lower()
        for bad in ("anthropic", "mistral", r"\bipo\b"):
            self.assertTrue(bad not in ws_src and bad not in ru_src, f"hardcoded term {bad!r}")

        fake_no = lambda _body: {"web": False, "query": "", "weather": False, "place": ""}
        self.assertTrue(web_search.decide(fake_no, "i would like the last 24h about SpaceX please").get("backstop"))
        self.assertTrue(web_search.decide(fake_no, "please give me the latest updates on Ferrari").get("backstop"))
        self.assertFalse(web_search.decide(fake_no, "help me reword this sentence to sound polite")["web"])
        self.assertTrue(web_search.STRONG_RECENCY_RE.search("dernières 24h sur la météo"))


class TestPhotoStreamingAndWebSearchGuards(unittest.TestCase):
    def test_photo_resolve_stream_rewriter_and_empty_verified_gating(self):
        imgs = [
            {"url": "https://images.ctfassets.net/n4ncz0i02v4l/5Kcaap3DR6wfem6LMx66A1/westminster-hall.jpg", "description": "Westminster"},
            {"url": "https://ichef.bbci.co.uk/news/1024/cpsprodpb/hero2.webp", "description": "Second photo"},
        ]
        raw = "### S1\n![Westminster](photo://1)\n\n### S2\n![Typo](https://images.ctfassets.net/n4ncz012v4l/5Kcaap3DR6wfem6LMx66A1/westminster-hall.jpg)\n"
        resolved = rich_ui.resolve_photo_refs(raw, imgs)
        self.assertNotIn("photo://1", resolved)
        self.assertEqual(resolved.count(imgs[0]["url"]), 2)

        rw = rich_ui.PhotoStreamRewriter(imgs)
        pieces = []
        for tok in ("Intro!\n", "![First", " cap](pho", "to://2)\n", "\n![Second](photo://1)\n", "![Bad](photo://99)\nDone!"):
            out = rw.feed(tok)
            self.assertNotIn("photo://", out)
            pieces.append(out)
        joined = "".join(pieces) + rw.flush()
        self.assertIn(f"![First cap]({imgs[1]['url']}) ![Second]({imgs[0]['url']})", joined)
        self.assertNotIn("Bad", joined)

        # Gating: both _forward and _forward_translated skip PhotoStreamRewriter when verified_images is empty
        oai_sse = b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"Hi"},"finish_reason":null}]}\n\ndata: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
        anth_sse = b'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}\n\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
        with mock.patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
                mock.patch.object(rich_ui, "PhotoStreamRewriter", wraps=rich_ui.PhotoStreamRewriter) as spy_rw:
            with mock.patch.object(router.http.client, "HTTPConnection", return_value=_FakeHTTPConn(oai_sse)):
                _DummySSEHandler()._forward("/v1/chat/completions", {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "hi"}]}, {"tier": "fast", "model": router.MODELS["fast"], "_owui_stream": True, "_ui": {"verified_images": []}})
            with mock.patch.object(router.http.client, "HTTPConnection", return_value=_FakeHTTPConn(anth_sse)):
                _DummySSEHandler()._forward_translated({"model": "deep", "stream": True, "messages": [{"role": "user", "content": "hi"}]}, router.MODELS["deep"], 4096, {"tier": "deep", "model": router.MODELS["deep"], "_owui_stream": True, "_ui": {"verified_images": []}})
            spy_rw.assert_not_called()

    def test_ssrf_junk_filter_og_extraction_and_fetch_images_flag(self):
        for bad_url in (
            "http://example.com/photo.jpg", "https://127.0.0.1:8282/secret.png", "https://localhost/a.jpg",
            f"https://{'.'.join(('192', '168', '1', '10'))}/cam.jpg",
            "https://myhost." + "tail" + "1234.ts.net/img.jpg",
            "https://user:pass@example.com/a.jpg", "https://example.com:8443/a.jpg",
            "https://[::ffff:127.0.0.1]/a.jpg", "https://169.254.169.254/latest/meta-data/",
        ):
            self.assertFalse(web_search._is_public_https_url(bad_url), bad_url)

        raw_cands = [
            {"url": "https://cdn.example.com/assets/logo.svg", "description": "logo"},
            {"url": "https://cdn.example.com/favicon.ico", "description": "ico"},
            {"url": "https://docs.example.com/api/og?title=Docs&type=generic", "description": "og"},
            {"url": "https://news.example.com/2026/summit photo (1).jpg", "description": "summit"},
        ]
        with mock.patch.object(web_search, "_probe_single_image", side_effect=lambda it, timeout=2.5: it):
            verified = web_search.verify_images(raw_cands, max_keep=3)
        self.assertEqual([v["url"] for v in verified], ["https://news.example.com/2026/summit%20photo%20%281%29.jpg"])

        hdrs = email.message.Message()
        hdrs["Location"] = "http://127.0.0.1:4000/health"
        orig_check = web_search._is_public_https_url
        with mock.patch.object(web_search, "_is_public_https_url", side_effect=lambda u: True if u == "https://public.example.com/start" else orig_check(u)), \
                mock.patch.object(web_search._NO_REDIRECT_OPENER, "open", side_effect=urllib.error.HTTPError("https://public.example.com/start", 302, "Found", hdrs, None)):
            with self.assertRaises(urllib.error.URLError):
                web_search.safe_open_public_https("https://public.example.com/start")

        yt_img = web_search._fetch_article_og_image({"title": "Keynote", "url": "https://www.youtube.com/watch?v=bLUewwVUMmg"}, 1)
        self.assertEqual(yt_img["url"], "https://i.ytimg.com/vi/bLUewwVUMmg/hqdefault.jpg")

        fake_html = b'<html><head><meta property="og:image" content="https://cdn.example.com/hero.jpg?w=1200&amp;q=85"></head></html>'
        og_resp = type("_OG", (), {"status": 206, "headers": {"Content-Type": "text/html"}, "read": lambda s, _n=32768: fake_html, "__enter__": lambda s: s, "__exit__": lambda s, *a: None})()
        with mock.patch.object(web_search, "_is_public_https_url", return_value=True), mock.patch.object(web_search._NO_REDIRECT_OPENER, "open", return_value=og_resp):
            og = web_search.extract_article_og_images([{"title": "ESA Launch", "url": "https://www.reuters.com/science/esa/"}], max_pages=1)
        self.assertEqual(og[0]["url"], "https://cdn.example.com/hero.jpg?w=1200&q=85")

        seen_bodies: list[dict] = []

        def _fake_tavily(url, body=None, headers=None, timeout=25):
            seen_bodies.append(dict(body or {}))
            return {"results": [{"title": "FX", "url": "https://example.com/fx", "content": "1.18"}], "images": ["https://cdn.example.com/a.jpg"], "usage": {"credits": 2}}

        with tempfile.TemporaryDirectory() as td:
            key_p = Path(td) / "key.txt"
            key_p.write_text("test-key", encoding="utf-8")
            with mock.patch.object(web_search, "KEY_FILE", key_p), \
                    mock.patch.object(web_search, "_http_json", side_effect=_fake_tavily), \
                    mock.patch.object(web_search, "_add_usage"), \
                    mock.patch.object(web_search, "_collect_verified_images", return_value=[{"url": "https://cdn.example.com/a.jpg", "description": "A"}]) as spy_col:
                web_search.search("GBP EUR rate")
                self.assertFalse(seen_bodies[-1]["include_images"])
                spy_col.assert_not_called()

                web_search.lookup("k1", {"web": True, "query": "GBP to EUR exchange rate"}, user_message="what is the GBP to EUR exchange rate right now?", for_slides=False)
                self.assertFalse(seen_bodies[-1]["include_images"])
                spy_col.assert_not_called()

                web_search.lookup("k2", {"web": True, "query": "GBP to EUR exchange rate"}, user_message="what is the GBP to EUR exchange rate right now?", for_slides=True)
                self.assertTrue(seen_bodies[-1]["include_images"])
                spy_col.assert_called_once()

    def test_geocode_cache_and_pipelined_collect_budget_no_hang(self):
        geo_calls = []

        def _fake_meteo(url, *_a, **_kw):
            if "geocoding-api" in url:
                geo_calls.append(url)
                return {"results": [{"name": "Testville", "admin1": "Testshire", "country": "UK", "latitude": 51.5, "longitude": -0.1}]}
            return {
                "timezone": "Europe/London",
                "current": {"temperature_2m": 10.0, "apparent_temperature": 9.0, "weather_code": 1, "wind_speed_10m": 12.0, "precipitation": 0.0},
                "daily": {"time": ["2026-11-19"], "weather_code": [1], "temperature_2m_min": [6.0], "temperature_2m_max": [12.0], "precipitation_probability_max": [10], "precipitation_sum": [0.0], "wind_speed_10m_max": [15.0], "sunrise": ["2026-11-19T07:25"], "sunset": ["2026-11-19T16:07"]},
            }

        saved_cache = dict(web_search._GEOCODE_CACHE)
        web_search._GEOCODE_CACHE.clear()
        try:
            with mock.patch.object(web_search, "_http_json", side_effect=_fake_meteo):
                web_search.weather_rich("Testville")
                web_search.weather_rich("Testville, UK")
            self.assertEqual(len(geo_calls), 1)
        finally:
            web_search._GEOCODE_CACHE.clear()
            web_search._GEOCODE_CACHE.update(saved_cache)

        release_hung = threading.Event()

        def _fake_og(item, idx, timeout=2.0):
            if idx == 1:
                return {"url": "https://cdn.example.com/fast.jpg", "description": "Source [1] — Fast"}
            release_hung.wait(timeout=10.0)
            return {"url": "https://cdn.example.com/slow.jpg", "description": "Source [2] — Slow"}

        try:
            t0 = time.monotonic()
            with mock.patch.object(web_search, "_fetch_article_og_image", side_effect=_fake_og), \
                    mock.patch.object(web_search, "_probe_single_image", side_effect=lambda it, timeout=2.0: it):
                got = web_search._collect_verified_images([{"url": "https://a.example.com/1"}, {"url": "https://b.example.com/2"}], [], max_pages=2, max_keep=1, budget_s=0.5)
            self.assertEqual([g["url"] for g in got], ["https://cdn.example.com/fast.jpg"])
            self.assertLess(time.monotonic() - t0, 0.35)
        finally:
            release_hung.set()


class TestRouterPreambleFallbackPhotosAndFastTools(unittest.TestCase):
    def test_owui_preamble_fallback_photos_and_fast_tool_stripping(self):
        self.assertEqual(rich_ui.extract_markdown_image_urls("Story:\n![A](https://ichef.bbci.co.uk/p.jpg)"), ["https://ichef.bbci.co.uk/p.jpg"])
        self.assertEqual(rich_ui.extract_markdown_image_urls("Plain link [BBC](https://www.bbc.co.uk)."), [])

        h = _DummySSEHandler()
        self.assertTrue(h._is_openwebui_stream("openai", {"model": "auto", "stream": True, "messages": []}))
        self.assertFalse(h._is_openwebui_stream("openai", {"model": "local-think", "stream": True, "tools": [{"function": {"name": "bash"}}], "messages": []}))

        entry = {
            "asked": "auto", "tier": "fast", "model": router.MODELS["fast"],
            "_owui_stream": True, "_owui_selected_model": "fast", "_owui_loading_status": True,
            "_ui": {
                "sources": rich_ui.source_events_for_search([{"title": "BBC", "url": "https://www.bbc.co.uk/news", "content": "Top", "published": "2026-11-19"}]),
                "embed_html": rich_ui.build_weather_card_html({"place": "London", "current": {"temp": 9}, "daily": []}),
                "verified_images": [{"url": "https://ichef.bbci.co.uk/1.jpg", "description": "One"}, {"url": "https://ichef.bbci.co.uk/2.jpg", "description": "Two"}],
                "visual_topic": True,
                "status_done": rich_ui.status_event("Searched 1 site · 2 photos", done=True),
            },
        }
        ui_meta = h._emit_owui_preamble(entry)
        h._clear_owui_loading_status(entry, ui_meta)
        n0 = len(h.wfile.getvalue())
        h._emit_owui_fallback_photos(entry, ui_meta, "![One](https://ichef.bbci.co.uk/1.jpg)\n![Two](https://ichef.bbci.co.uk/2.jpg)")
        self.assertEqual(len(h.wfile.getvalue()), n0)
        h._emit_owui_fallback_photos(entry, ui_meta, "### Updates\n" + ("Summary sentence [1]. " * 10))
        stream_txt = h.wfile.getvalue().decode("utf-8")
        for expected in ('"selected_model_id": "fast"', '"type": "status"', '"type": "embeds"', "![One](https://ichef.bbci.co.uk/1.jpg) ![Two](https://ichef.bbci.co.uk/2.jpg)"):
            self.assertIn(expected, stream_txt)
        self.assertNotIn('"type": "files"', stream_txt)

        tools = [{"type": "function", "function": {"name": n}} for n in ("get_current_timestamp", "calculate_timestamp", "search_notes", "browser_action", "run_command")]

        class _Cap(router.Handler):
            def __init__(self): self._sse_started = False
            def _forward(self, path, body, ent): return ent

        b_qa = {"model": "fast", "stream": True, "tools": list(tools), "messages": [{"role": "user", "content": "explain photosynthesis"}]}
        ent_qa = _Cap()._dispatch("/v1/chat/completions", "openai", b_qa, "fast", router.MODELS["fast"], False, None, {}, {"tier": "fast"})
        self.assertTrue(not b_qa.get("tools") and ent_qa.get("tools_dropped") == 5)

        b_notes = {"model": "fast", "stream": True, "tools": list(tools), "messages": [{"role": "user", "content": "search in my notes for shopping list"}]}
        _Cap()._dispatch("/v1/chat/completions", "openai", b_notes, "fast", router.MODELS["fast"], False, None, {}, {"tier": "fast"})
        kept = {t["function"]["name"] for t in b_notes.get("tools") or []}
        self.assertTrue("search_notes" in kept and "run_command" not in kept and "browser_action" not in kept)


if __name__ == "__main__":
    unittest.main()
