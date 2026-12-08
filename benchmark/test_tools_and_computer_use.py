"""Offline unittest suite for custom tools, image gen/edit, voice routing, NorthCUA & power-tool parsers.

Run standalone: `python -I test_tools_and_computer_use.py`
Or via discovery: `python -I -m unittest discover -s <benchmark_dir> -p "test_*.py"`
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOME = Path.home()
SCRIPTS_DIR = HOME / ".lmstudio" / "scripts"
AI_DIR = HOME / "AI"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import northcua_harness  # noqa: E402
import page_text         # noqa: E402
import router            # noqa: E402
import voice_tts         # noqa: E402


def _tool(name: str, desc: str = "") -> dict:
    fn = {"name": name, "parameters": {"type": "object", "properties": {}}}
    if desc:
        fn["description"] = desc
    return {"type": "function", "function": fn}


OWUI_BUILTINS = [_tool("get_current_timestamp"), _tool("calculate_timestamp")]
IMAGE_TOOLS = OWUI_BUILTINS + [_tool("generate_image"), _tool("edit_image")]
CUSTOM_TOOLS = OWUI_BUILTINS + [
    _tool("generate_slides", "Create native PowerPoint (.pptx) slides."),
    _tool("inspect_slides", "Inspect an attached .pptx presentation."),
    _tool("edit_presentation", "Edit an existing .pptx presentation."),
    _tool("list_upcoming_events"), _tool("search_emails"), _tool("read_email_thread"),
    _tool("create_email_draft"), _tool("get_youtube_transcript"),
    _tool("get_market_quote"), _tool("compare_tickers"),
    _tool("smart_home_lights", "Control smart home lights and scenes."),
]


def _fake_llm_conn(payload: dict):
    raw = json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode("utf-8")

    class _Conn:
        def __init__(self, *_a, **_kw): pass
        def request(self, *_a, **_kw): pass
        def getresponse(self): return type("_R", (), {"status": 200, "read": lambda s: raw})()
        def close(self): pass

    return _Conn


def _capture_dispatch(body: dict, tier: str, model: str) -> tuple[dict, dict]:
    captured: dict = {}

    class _Spy(router.Handler):
        def __init__(self): self._sse_started = False
        def _forward(self, _p, b_out, entry): captured.update(body=b_out, entry=entry); return "ok"
        def _forward_translated(self, b_out, _m, _b, entry): captured.update(body=b_out, entry=entry); return "ok"

    think = tier in ("think", "deep")
    _Spy()._dispatch("/v1/chat/completions", "openai", body, tier, model, think, 4096 if think else None, {}, {"tier": tier, "model": model})
    return captured["body"], captured["entry"]


def _load_mod(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCustomToolsAndFastPaths(unittest.TestCase):
    def setUp(self):
        router._unified_route_cache.clear()
        router._conversation_tier.clear()

    def tearDown(self):
        router._unified_route_cache.clear()
        router._conversation_tier.clear()

    def test_coding_agent_tools_preserved_and_skip_custom_router(self):
        agent_tools = [_tool(n, n) for n in ("read", "write", "edit", "bash", "glob", "grep", "list", "webfetch", "todowrite", "scene3d_make_3d_scene")]
        body = {"model": "local-qwen4", "tools": agent_tools, "messages": [{"role": "user", "content": "Recover commit from git reflog and fix calc.py"}]}
        self.assertTrue(router.is_coding_agent_tools(body))
        with mock.patch.object(router.http.client, "HTTPConnection", side_effect=AssertionError("LLM must not run")):
            self.assertEqual(router.select_custom_tools(body)["tools"], set())

    def test_zero_ms_fastpaths_and_code_exclusions(self):
        with mock.patch.object(router.http.client, "HTTPConnection", side_effect=AssertionError("fast-path must not hit LLM")):
            mid = {
                "tools": CUSTOM_TOOLS,
                "messages": [
                    {"role": "user", "content": "Check my inbox"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "search_emails", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "[]"},
                ],
            }
            u_mid = router.classify_unified(mid)
            self.assertEqual((u_mid["source"], set(u_mid["tools"])), ("fastpath:mid_loop", router.GOOGLE_WORKSPACE_TOOLS))

            u_yt = router.classify_unified({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Summarize https://www.youtube.com/watch?v=dQw4w9WgXcQ"}]})
            self.assertEqual((u_yt["source"], u_yt["tools"]), ("fastpath:youtube", ("get_youtube_transcript",)))

            u_pp = router.classify_unified({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "<attached_files><file name='template.pptx'/></attached_files>Update Q4"}]})
            self.assertEqual((u_pp["source"], set(u_pp["tools"])), ("fastpath:pptx", router.SLIDES_TOOLS))

            u_oc = router.classify_unified({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Use opencode to refactor the CLI package"}]})
            self.assertEqual((u_oc["source"], u_oc["shape"], u_oc["route"]), ("fastpath:opencode", "opencode", "code_opencode"))

        stub_code = {"tools": [], "route": "code_chat", "web": False, "weather": False, "place": "", "query": ""}
        with mock.patch.object(router.http.client, "HTTPConnection", _fake_llm_conn(stub_code)), mock.patch.object(router, "count_internal"):
            u_ytc = router.classify_unified({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Write a Python script to scrape https://www.youtube.com/watch?v=dQw4w9WgXcQ"}]})
            self.assertEqual((u_ytc["source"], u_ytc["tools"]), ("unified", ()))
            u_ppc = router.classify_unified({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Write a python-pptx script to parse deck.pptx"}]})
            self.assertEqual((u_ppc["source"], u_ppc["tools"]), ("unified", ()))

    def test_discover_siblings_and_unseen_tool_generic_brief(self):
        cat = dict(router.discover_custom_tools({"tools": CUSTOM_TOOLS + [_tool("generate_image"), _tool("build_advanced_deck")]}))
        self.assertIn("smart_home_lights", cat)
        self.assertEqual(cat["search_emails"], router.KNOWN_TOOL_FALLBACK_DESCS["search_emails"])
        for excluded in ("get_current_timestamp", "generate_image", "build_advanced_deck"):
            self.assertNotIn(excluded, cat)

        gw_llm = {"tools": ["search_emails"], "route": "deep", "web": False, "weather": False, "place": "", "query": ""}
        with mock.patch.object(router.http.client, "HTTPConnection", _fake_llm_conn(gw_llm)), mock.patch.object(router, "count_internal"):
            sel_gw = router.select_custom_tools({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Check my recent emails from school"}]})
        self.assertEqual((sel_gw["tools"], sel_gw["tier"], sel_gw["skip_web"]), (router.GOOGLE_WORKSPACE_TOOLS, "deep", True))

        sh_llm = {"tools": ["smart_home_lights"], "route": "deep", "web": False, "weather": False, "place": "", "query": ""}
        with mock.patch.object(router.http.client, "HTTPConnection", _fake_llm_conn(sh_llm)), mock.patch.object(router, "count_internal"):
            sel_sh = router.select_custom_tools({"tools": CUSTOM_TOOLS, "messages": [{"role": "user", "content": "Turn on the living room lights"}]})
        self.assertEqual((sel_sh["tools"], sel_sh["system"], sel_sh["budget"]), ({"smart_home_lights"}, router.GENERIC_CUSTOM_TOOL_SYSTEM, 4096))

    def test_route_check_zero_ms_skips_and_explicit_toggle_tools(self):
        base_msg = [{"role": "user", "content": "Build a multi-file Python CLI with pytest"}]
        with mock.patch.object(router.http.client, "HTTPConnection", side_effect=AssertionError("must skip LLM")):
            for extra, exp_tier in (
                ({"tool_ids": ["server:mcp:desktop_use"]}, None),
                ({"tool_ids": ["advanced_deck"]}, "deep"),
                ({"tool_ids": ["family_table"]}, "deep"),
                ({"features": {"image_generation": True}}, "fast"),
            ):
                rc = router.route_check({"messages": base_msg, **extra})
                self.assertEqual(rc["dispatch"], "chat", extra)
                if exp_tier:
                    self.assertEqual(rc.get("tier"), exp_tier, extra)

            for tool_name, expected_sys in (("build_advanced_deck", router.ADVANCED_DECK_SYSTEM), ("generate_family_table", router.FAMILY_TABLE_SYSTEM)):
                body = {"model": "auto", "tools": CUSTOM_TOOLS + [_tool(tool_name)], "messages": [{"role": "user", "content": "Run this now"}]}
                self.assertEqual(router.decide(body, "openai")[0::2], ("deep", True))
                b_out, _ = _capture_dispatch(json.loads(json.dumps(body)), "deep", router.MODELS["deep"])
                self.assertEqual({t["function"]["name"] for t in b_out.get("tools") or []}, {tool_name})
                self.assertIn(expected_sys[:60], " ".join(str(m.get("content")) for m in b_out["messages"] if m.get("role") == "system"))


class TestImageGenerationEditingAndOCR(unittest.TestCase):
    def test_en_fr_image_gen_idioms_code_and_ocr_guards(self):
        for pos in ("generate an image of a sunlit bookshop", "draw a cyberpunk cat", "dessine-moi un chat cyberpunk", "Create a Pixar-style 3D illustration of a robot"):
            self.assertTrue(router.is_image_gen_request(pos), pos)
            self.assertTrue(router.has_image_gen_intent({"messages": [{"role": "user", "content": pos}]}), pos)
        for neg in ("what conclusion can we draw from this?", "write a python script to draw a cyberpunk cat", "Build a 3D solar system in Three.js", "Generate an SVG icon in HTML/CSS", "Take a screenshot of my desktop"):
            self.assertFalse(router.is_image_gen_request(neg), neg)
            self.assertFalse(router.has_image_gen_intent({"messages": [{"role": "user", "content": neg}]}), neg)

        for ocr_prompt in ("convert this table to markdown", "turn this receipt into JSON"):
            ocr_body = {"messages": [{"role": "user", "content": [{"type": "text", "text": ocr_prompt}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}
            self.assertFalse(router.has_image_gen_intent(ocr_body), ocr_prompt)

        up_url = "/api/v1/files/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/content"
        edit_body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": f'<attached_files><file type="image" url="{up_url}" content_type="image/png" name="cat.png"/></attached_files>\nput sunglasses on him'},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]}]}
        self.assertTrue(router.has_image_gen_intent(edit_body))
        self.assertEqual(router._chat_image_file_urls(edit_body["messages"]), [up_url])

    def test_b64_token_cap_bare_uuid_and_post_image_turn2(self):
        raw_uuid, pdf_uuid = "14c38e4d-45fd-43fb-9f11-8db546f280d2", "99999999-8888-7777-6666-555555555555"
        big_msg = {
            "model": "auto", "tools": IMAGE_TOOLS,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": f'<attached_files><file type="file" id="{pdf_uuid}" url="{pdf_uuid}" content_type="application/pdf" name="notes.pdf"/><file type="file" id="{raw_uuid}" url="{raw_uuid}" content_type="image/png" name="shot.png"/></attached_files>\nAdd a hat'},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + ("A" * 950_000)}},
            ]}],
        }
        stripped, n_imgs = router._strip_b64_images(big_msg["messages"])
        self.assertEqual(n_imgs, 1)
        self.assertNotIn("AAAA", json.dumps(stripped))
        self.assertTrue(1000 < router.estimate_tokens(big_msg) < 5000)
        self.assertEqual(router._chat_image_file_urls(big_msg["messages"]), [raw_uuid])

        turn2_ok = {
            "model": "auto", "tools": list(IMAGE_TOOLS),
            "messages": [
                {"role": "user", "content": "Generate an image of a bookshop"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "generate_image", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"status": "success", "images": ["/api/v1/files/abc/content"]})},
            ],
        }
        self.assertEqual(_capture_dispatch(turn2_ok, "fast", router.MODELS["fast"])[0].get("tool_choice"), "none")

        turn2_err = {
            "model": "auto", "tools": list(IMAGE_TOOLS),
            "messages": [
                {"role": "user", "content": "Generate an image of a bookshop"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "generate_image", "arguments": "{}"}}, {"id": "c2", "function": {"name": "get_current_timestamp", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"status": "error"})},
                {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"status": "success"})},
            ],
        }
        self.assertNotEqual(_capture_dispatch(turn2_err, "fast", router.MODELS["fast"])[0].get("tool_choice"), "none")

    def test_parse_images_edit_request_and_coerce_urls(self):
        b = "----TestBoundary42"
        mp = (
            f'--{b}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nAdd hat\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="image[]"; filename="a.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode() + b"\x89PNG1" + (
            f'\r\n--{b}\r\nContent-Disposition: form-data; name="image[]"; filename="b.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode() + b"\x89PNG2" + f"\r\n--{b}--\r\n".encode()
        fields, imgs = router._parse_images_edit_request(f"multipart/form-data; boundary={b}", mp)
        self.assertEqual((fields["prompt"], [i[0] for i in imgs]), ("Add hat", [b"\x89PNG1", b"\x89PNG2"]))
        jf, ji = router._parse_images_edit_request("application/json", json.dumps({"prompt": "Swap", "image": "data:image/png;base64," + base64.b64encode(b"XYZ").decode()}).encode())
        self.assertEqual((jf["prompt"], ji[0][0]), ("Swap", b"XYZ"))

        pan_path = AI_DIR / "open-webui" / "patch_agent_names.py"
        if not pan_path.is_file():
            self.skipTest("open-webui/patch_agent_names.py not installed")
        pan = _load_mod(pan_path, "test_patch_agent_names")
        u1, u2 = "/api/v1/files/a/content", "/api/v1/files/b/content"
        for raw, exp in (([u1], [u1]), (json.dumps([u1]), [u1]), (f"['{u1}']", [u1]), ([json.dumps([u1, u2])], [u1, u2]), (u1, [u1])):
            self.assertEqual(pan._coerce_edit_image_urls(raw), exp)


class TestVoiceRoutingAndChunking(unittest.TestCase):
    def test_voice_chat_intent_exclusions_and_story_backref(self):
        for pos in ("Read this story in my voice:\nOnce upon a time, a tiny fox lived under an oak tree.", "Lis cette histoire avec ma voix:\nIl était une fois un petit renard."):
            self.assertTrue(voice_tts.is_voice_narration_request(pos), pos)
            self.assertTrue(router.is_voice_chat_request({"model": "auto", "messages": [{"role": "user", "content": pos}]}, "openai")[0])
        for neg in ("How can I clone my voice locally?", "Write a Python script to narrate a story in my voice", "### Task:\nGenerate a concise title"):
            self.assertFalse(voice_tts.is_voice_narration_request(neg), neg)
        self.assertTrue(router.is_voice_chat_request({"model": "voice", "messages": [{"role": "user", "content": "Hello."}]})[0])
        self.assertFalse(router.is_voice_chat_request({"model": "voice", "messages": [{"role": "user", "content": "### Task:\nTitle"}]})[0])
        msgs = [
            {"role": "user", "content": "Write a bedtime story"},
            {"role": "assistant", "content": "Once upon a time there was a sleepy little owl who counted silver stars every winter evening before bed."},
            {"role": "user", "content": "Read that story in my voice"},
        ]
        self.assertIn("sleepy little owl", router.Handler._resolve_story_input(msgs))

    def test_voice_text_chunking(self):
        tc_path = AI_DIR / "voice-tts" / "text_chunks.py"
        if not tc_path.is_file():
            self.skipTest("voice-tts/text_chunks.py not installed")
        tc = _load_mod(tc_path, "test_voice_text_chunks")
        self.assertEqual(tc.detect_language("Il était une fois un petit chat sous la lune."), "fr")
        self.assertEqual(tc.detect_language("Once upon a time a little cat dreamed under the moon."), "en")
        opts = tc.parse_story_request("Compare both in French exaggeration 0.7:\nIl était une fois un loup.")
        self.assertEqual((opts["engine"], opts["language"], opts["exaggeration"], opts["story_text"]), ("both", "fr", 0.7, "Il était une fois un loup."))
        chunks = tc.chunk_story("# The Little Fox\n\nMr. Fox walked through the forest. He saw 3.5 glowing berries!\n\nThen he went home.", language="en", target_chars=80, max_chars=120)
        self.assertTrue(len(chunks) >= 3 and chunks[0]["is_heading"] and all(len(c["text"]) <= 120 for c in chunks))


class TestNorthCUARule3AndPageText(unittest.TestCase):
    def test_desktop_and_browser_phrase_boundaries_and_start_url(self):
        for q in ("Use the desktop to open Calculator", "Sur mon bureau, ouvre le Bloc-notes", "can you open my windows update menu please", "peux-tu ouvrir le gestionnaire des tâches ?"):
            self.assertTrue(northcua_harness.is_desktop_task(q), q)
        for q in ("How do I open Windows Update?", "Comment changer le fond d'écran de mon bureau Windows ?", "Why does Remote Desktop disconnect when I lock my screen?"):
            self.assertFalse(northcua_harness.is_desktop_task(q), q)
        for q in ("open the browser and go to metoffice.gov.uk to check the forecast", "ouvre le navigateur et va sur wikipedia.org pour chercher Alan Turing", "go on timeout and find what's happening next weekend", "use NorthCUA harness to check Hacker News"):
            self.assertTrue(northcua_harness.is_browser_task(q), q)
        for q in ("How do I navigate to the display settings in Windows 11?", "is it safe to start the browser and leave it open overnight?", "can you go on a walk tomorrow?", "Pourquoi ma page s'affiche mal quand j'utilise le navigateur sur mon téléphone ?"):
            self.assertFalse(northcua_harness.is_browser_task(q), q)
        self.assertEqual(northcua_harness.extract_start_url("go on timeout and check weekend"), "https://www.timeout.com/london")
        self.assertEqual(northcua_harness.extract_start_url("check https://example.com/news."), "https://example.com/news")
        self.assertEqual(northcua_harness.extract_start_url("random question"), "https://duckduckgo.com")

    def test_followup_classification_via_should_run_browser_loop(self):
        prior_web = [
            {"role": "user", "content": "What events are on at The O2 on Sunday?"},
            {"role": "assistant", "content": "Events at https://www.theo2.co.uk/events: Band A (£48), Band B (£35)."},
        ]
        for q in ("which one is cheaper?", "put those in a markdown table", "lequel est le moins cher ?", "traduis la réponse en français"):
            self.assertIsNone(northcua_harness.should_run_browser_loop({"model": "screen", "messages": prior_web + [{"role": "user", "content": q}]}, q)[0], q)
        for q in ("now check Saturday's events", "go to https://www.bbc.co.uk/news and check the top story", "clique sur le premier événement pour voir les détails", "et pour lundi 9 novembre ?"):
            self.assertEqual(northcua_harness.should_run_browser_loop({"model": "screen", "messages": prior_web + [{"role": "user", "content": q}]}, q)[0], "playwright", q)

        d_tools = [_tool("desktop_use_desktop_use")]
        prior_desk = [{"role": "user", "content": "What windows are open?"}, {"role": "assistant", "content": "Editor on the left, browser on the right."}]
        with mock.patch.object(northcua_harness, "available", return_value=True):
            self.assertIsNone(northcua_harness.should_run_browser_loop({"tools": d_tools, "messages": prior_desk + [{"role": "user", "content": "Which window was on the left side?"}]}, "Which window was on the left side?")[0])
            self.assertEqual(northcua_harness.should_run_browser_loop({"tools": d_tools, "messages": prior_desk + [{"role": "user", "content": "Now click the Start button"}]}, "Now click the Start button")[0], "desktop")

    def test_owui_playwright_open_terminal_coexistence_and_rule3(self):
        headed = [_tool("browser_browser_navigate"), _tool("browser_browser_snapshot")]
        headless = [_tool("browser_headless_browser_navigate"), _tool("browser_headless_browser_snapshot")]
        standalone = [_tool("browser_navigate"), _tool("browser_snapshot")]
        msg = [{"role": "user", "content": "check timeout london"}]
        self.assertEqual(northcua_harness.should_run_browser_loop({"tools": headed, "messages": msg}, "check timeout london"), ("playwright", True))
        self.assertEqual(northcua_harness.should_run_browser_loop({"tools": headless, "messages": msg}, "check timeout london"), ("playwright", False))
        self.assertEqual(northcua_harness.should_run_browser_loop({"tools": standalone, "messages": msg}, "check timeout london"), (None, True))

        ot_tools = [_tool(n) for n in ("run_command", "write_file", "browser_action", "browser_tabs", "desktop_action", "desktop_screenshot")]
        self.assertEqual(router.computer_use_tools({"tools": OWUI_BUILTINS + ot_tools}), "")
        self.assertEqual(router.computer_use_tools({"tools": OWUI_BUILTINS + ot_tools + [_tool("desktop_use_desktop_use")]}), "Desktop Use tool")
        self.assertIn("GUI/browser tools", router.computer_use_tools({"tools": OWUI_BUILTINS + ot_tools + headed}))

        cc_pw = {"model": "local-auto", "messages": [{"role": "user", "content": "open localhost:3000 and test login"}], "tools": [_tool(n) for n in ("bash", "edit", "write", "mcp__playwright__browser_navigate", "mcp__playwright__browser_click")]}
        self.assertEqual(router.computer_use_tools(cc_pw), "")
        self.assertEqual(router.decide(cc_pw, "openai")[0], "think")

        ot_sys = 'You have access to a computer running Windows 10 on host "PC".\n\nUse your tools to directly interact with the system — run commands.\n\nWhen delivering created or updated files, call display_file.'
        b_keep = {"messages": [{"role": "system", "content": "Be concise.\n\n" + ot_sys}, {"role": "user", "content": "hi"}]}
        self.assertTrue(router.strip_dropped_open_terminal_prompt(b_keep))
        self.assertEqual(b_keep["messages"][0]["content"], "Be concise.")
        self.assertFalse(router.strip_dropped_open_terminal_prompt({"messages": [{"role": "system", "content": ot_sys}], "tools": ot_tools}))

    def test_page_text_shrink_compresses_and_preserves_actionable_refs(self):
        self.assertFalse(page_text.is_snapshot("Just plain text without refs."))
        lines = ['- main [ref=e1]:', '  - navigation [ref=e2]:', '    - /url: https://example.com/nav', '    - link "Home" [ref=e3] [cursor=pointer]', '    - textbox "Search site" [ref=e4] [active]']
        for i in range(5, 180):
            lines.extend([f'  - generic [ref=e{i}]:', f'    - paragraph [ref=e{i + 500}] [level=2]: Filler content line number {i} for snapshot test.', '    - /url: https://example.com/ignored'])
        lines.append('  - button "Submit Order" [ref=e999] [cursor=pointer]')
        snap = "\n".join(lines)
        self.assertTrue(page_text.is_snapshot(snap))
        comp = page_text.compress(snap)
        self.assertLess(len(comp), len(snap) * 0.6)
        for kept in ("[ref=e3]", "[ref=e4]", "[ref=e999]"):
            self.assertIn(kept, comp)
        for dropped in ("[ref=e505]", "/url:", "[cursor=pointer]"):
            self.assertNotIn(dropped, comp)
        shrunk = page_text.shrink(snap, limit=1200)
        self.assertTrue("characters of this page left out" in shrunk and len(shrunk) <= 1400)
        self.assertIn("[ref=e3]", shrunk)
        self.assertIn("[ref=e999]", shrunk)


class TestPowerToolOfflineParsers(unittest.TestCase):
    def test_youtube_id_and_finance_symbol_parsers(self):
        yt_path = AI_DIR / "open-webui" / "tools" / "youtube_transcript.py"
        if yt_path.is_file():
            try:
                yt = _load_mod(yt_path, "test_owui_yt_parser")
            except ImportError as exc:
                self.skipTest(f"youtube_transcript optional dep missing: {exc}")
            for raw in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12s", "https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/shorts/dQw4w9WgXcQ", "https://www.youtube.com/live/dQw4w9WgXcQ", "dQw4w9WgXcQ"):
                self.assertEqual(yt._extract_video_id(raw), "dQw4w9WgXcQ", raw)
            self.assertIsNone(yt._extract_video_id("not a video"))

        fin_path = AI_DIR / "market-finance" / "finance_cli.py"
        if fin_path.is_file():
            fin = _load_mod(fin_path, "test_finance_cli_parser")
            for raw, exp in (("GBP/EUR", "GBPEUR=X"), ("Bitcoin", "BTC-USD"), ("FTSE 100", "^FTSE"), ("$NVDA", "NVDA")):
                self.assertEqual(fin.resolve_symbol(raw), exp)

    def test_generate_slides_and_advanced_deck_offline_helpers(self):
        block_owui = {"open_webui": None, "fastapi": None, "starlette": None, "httpx": None}
        gs_path = AI_DIR / "open-webui" / "tools" / "generate_slides.py"
        if gs_path.is_file():
            try:
                from pptx import Presentation
                with mock.patch.dict(sys.modules, block_owui):
                    gs = _load_mod(gs_path, "test_gen_slides_offline")
            except ImportError as exc:
                self.skipTest(f"python-pptx or pydantic not installed: {exc}")
            tool = gs.Tools()
            with tempfile.TemporaryDirectory() as tmp:
                tool.valves.pptx_export_dir = tmp
                tool.valves.image_generation = False
                deck = {"title": "Stack Test", "theme": "midnight", "slides": [{"layout": "cover", "title": "Local AI", "subtitle": "Offline PPTX"}, {"layout": "bullets", "title": "Highlights", "bullets": ["Fast test", "Zero network"]}]}
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    res = asyncio.run(tool.generate_slides(content=json.dumps(deck)))
                self.assertIn(".pptx", res)
                files = list(Path(tmp).glob("*.pptx"))
                self.assertEqual((len(files), len(Presentation(str(files[0])).slides)), (1, 2))

        adv_path = AI_DIR / "open-webui" / "tools" / "advanced_deck.py"
        if not adv_path.is_file():
            self.skipTest("advanced_deck.py not installed")
        try:
            with mock.patch.dict(sys.modules, block_owui):
                adv = _load_mod(adv_path, "test_adv_deck_offline")
        except ImportError as exc:
            self.skipTest(f"advanced_deck optional dep missing: {exc}")

        fixed = adv._ensure_widescreen_code("from pptx import Presentation\nfrom pptx.util import Inches\nfrom pptx.enum.shapes import MSO_ANCHOR\nprs = Presentation()\nshp = MSO_SHAPE.ROUNDED_RECTANGLE\nprs.save('deck.pptx')\n")
        self.assertIn("prs.slide_width = Inches(13.333)", fixed)
        self.assertIn("from pptx.enum.text import MSO_ANCHOR", fixed)
        self.assertIn("from pptx.enum.shapes import MSO_SHAPE", fixed)
        patched = adv._apply_surgical_patches("x = 1\ny = 2\nBAD\nprs = Presentation()\n", "<<<<<<< SEARCH\ny = 2\n=======\ny = 42\n>>>>>>> REPLACE\n\n<<<<<<< SEARCH\nBAD\n=======\n>>>>>>> REPLACE")
        self.assertTrue("y = 42" in patched and "BAD" not in patched and "prs.slide_width = Inches(13.333)" in patched)
        self.assertEqual(adv._choose_slide_count(0, "Un deck rapide de résumé sur la mode hiver 2026"), 5)
        self.assertTrue(adv._is_editorial_visual_topic("Architecture et design intérieur minimaliste 2026"))
        self.assertFalse(adv._is_editorial_visual_topic("Fashion market size, revenue and CapEx valuation 2026"))


if __name__ == "__main__":
    unittest.main()
