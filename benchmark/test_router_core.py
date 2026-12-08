"""Offline unittest suite for core router contracts: local_guard, GPU state machine,
warm-stay Qwen 4, internal flags, aliases/context fitting, Gemma opt-in thinking,
coding briefs/HTML surgical merge, and ensure_cpu_models() fast path.
"""
import copy
import http.server
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_BENCH_DIR = str(Path(__file__).resolve().parent)
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from _test_helpers import (  # noqa: E402
    clear_router_caches,
    make_spy_handler,
    wait_until,
)
import html_files   # noqa: E402
import local_guard  # noqa: E402
import router       # noqa: E402

OWUI_FULL_TOOLS = [
    {"type": "function", "function": {"name": "generate_image", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "edit_image", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_current_timestamp", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "calculate_timestamp", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "add_memory", "parameters": {"type": "object", "properties": {}}}},
]

AGENT_TOOLS = [
    {"type": "function", "function": {"name": "bash", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "write", "parameters": {"type": "object", "properties": {}}}},
]


def _img_content(text):
    return [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
    ]


class TestLocalGuard(unittest.TestCase):
    def test_host_allowlist_and_extra_hostnames(self):
        for host in ("127.0.0.1:4000", "localhost:4000", "[::1]:4000", "LOCALHOST"):
            self.assertIsNone(local_guard.refuse_reason({"Host": host}), host)
        for bad in ("evil.example:4000", "<lan-ip>:4000", ""):
            self.assertIsNotNone(local_guard.refuse_reason({"Host": bad}), bad)
        self.assertIsNotNone(local_guard.refuse_reason({}))
        self.assertIsNone(
            local_guard.refuse_reason({"Host": "custom.local:8443"}, extra_hostnames=("custom.local",))
        )

    def test_origin_allowlist_and_extra_origins(self):
        self.assertIsNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Origin": "http://127.0.0.1:8282"}))
        self.assertIsNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Origin": "http://localhost:8282/"}))
        for bad_origin in ("null", "https://evil.example", "http://127.0.0.1:9999"):
            self.assertIsNotNone(
                local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Origin": bad_origin}),
                bad_origin,
            )
        self.assertIsNone(
            local_guard.refuse_reason(
                {"Host": "127.0.0.1:4000", "Origin": "https://trusted.example"},
                extra_origins=("https://trusted.example/",),
            )
        )

    def test_sec_fetch_site_rules(self):
        # Cross-site blocked when Origin is absent
        self.assertIsNotNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Sec-Fetch-Site": "cross-site"}))
        self.assertIsNone(local_guard.refuse_reason({"Host": "127.0.0.1:4000", "Sec-Fetch-Site": "same-origin"}))
        # Valid Origin overrides Sec-Fetch-Site: cross-site
        self.assertIsNone(
            local_guard.refuse_reason({
                "Host": "127.0.0.1:4000",
                "Origin": "http://127.0.0.1:8282",
                "Sec-Fetch-Site": "cross-site",
            })
        )
        # block_cross_site=False permits cross-site asset serving
        self.assertIsNone(
            local_guard.refuse_reason({"Host": "127.0.0.1:4001", "Sec-Fetch-Site": "cross-site"}, block_cross_site=False)
        )
        # Top-level navigate/document allowed ONLY when allow_cross_site_nav=True
        nav_hdrs = {
            "Host": "127.0.0.1:8945",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }
        self.assertIsNotNone(local_guard.refuse_reason(nav_hdrs, allow_cross_site_nav=False))
        self.assertIsNone(local_guard.refuse_reason(nav_hdrs, allow_cross_site_nav=True))
        # iframe and no-cors remain blocked even with allow_cross_site_nav=True
        self.assertIsNotNone(
            local_guard.refuse_reason({**nav_hdrs, "Sec-Fetch-Dest": "iframe"}, allow_cross_site_nav=True)
        )
        self.assertIsNotNone(
            local_guard.refuse_reason({**nav_hdrs, "Sec-Fetch-Mode": "no-cors"}, allow_cross_site_nav=True)
        )

    def test_exclusive_server_flags_and_double_bind_rejected(self):
        self.assertFalse(local_guard.ExclusiveServer.allow_reuse_address)
        self.assertTrue(local_guard.ExclusiveServer.daemon_threads)
        srv = local_guard.ExclusiveServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        try:
            port = srv.server_address[1]
            with self.assertRaises(OSError):
                dup = local_guard.ExclusiveServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
                dup.server_close()
        finally:
            srv.server_close()

    def test_socket_disconnected_states(self):
        self.assertFalse(local_guard.socket_disconnected(None))
        s1, s2 = socket.socketpair()
        try:
            self.assertFalse(local_guard.socket_disconnected(s1))
            s2.close()
            self.assertTrue(wait_until(lambda: local_guard.socket_disconnected(s1), timeout=1.0, step=0.01))
        finally:
            s1.close()
            s2.close()
        self.assertTrue(local_guard.socket_disconnected(s1))


class TestGpuStateMachine(unittest.TestCase):
    def setUp(self):
        clear_router_caches(router)
        self._saved_gpu = dict(router._gpu_state)
        self._saved_inflight = dict(router._model_inflight)
        self._saved_cpu = router._cpu_inflight
        self._saved_cpu_map = dict(router._cpu_model_inflight)
        with router._gpu:
            router._gpu_state.update(
                llm_inflight=0,
                image_busy=False,
                comfy_dirty=False,
                voice_busy=False,
                voice_dirty=False,
                transitioning=False,
            )
            router._model_inflight.clear()
            router._cpu_inflight = 0
            router._cpu_model_inflight.clear()

    def tearDown(self):
        with router._gpu:
            router._gpu_state.clear()
            router._gpu_state.update(self._saved_gpu)
            router._model_inflight.clear()
            router._model_inflight.update(self._saved_inflight)
            router._cpu_inflight = self._saved_cpu
            router._cpu_model_inflight.clear()
            router._cpu_model_inflight.update(self._saved_cpu_map)
            router._gpu.notify_all()
        clear_router_caches(router)

    def test_reentrant_llm_slot_no_deadlock_while_image_waiting(self):
        image_entered = threading.Event()
        thread_started = threading.Event()
        with patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)), \
             patch.object(router.comfy_images, "vram_free_mb", return_value=11000), \
             patch.object(router, "log"):
            with router.gpu_llm_slot("northcua-nano", timeout=2.0):
                def _wait_image():
                    thread_started.set()
                    with router.image_slot(timeout=2.0):
                        image_entered.set()

                t = threading.Thread(target=_wait_image)
                t.start()
                self.assertTrue(thread_started.wait(timeout=1.0))
                time.sleep(0.03)
                self.assertFalse(image_entered.is_set())
                # Re-entrant same-model acquisition must succeed immediately without deadlock
                with router.gpu_llm_slot("northcua-nano", timeout=1.0):
                    self.assertEqual(router._gpu_state["llm_inflight"], 2)
                    self.assertEqual(router._model_inflight.get("northcua-nano"), 2)
                self.assertEqual(router._gpu_state["llm_inflight"], 1)
            t.join(timeout=2.0)
            self.assertTrue(image_entered.is_set())

    def test_image_slot_busy_visibility_and_nonblocking_cpu_slot(self):
        with patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)), \
             patch.object(router.comfy_images, "vram_free_mb", return_value=11000), \
             patch.object(router, "log"):
            with router.image_slot(timeout=2.0):
                self.assertEqual(router.gpu_busy_with(router.MODELS["deep"]), "qwen-image-2.1")
                self.assertIsNone(router.gpu_busy_with(router.FLASH_MODEL))
                with router.cpu_slot(router.FLASH_MODEL):
                    self.assertEqual(router._cpu_inflight, 1)
                    self.assertEqual(router._cpu_model_inflight.get(router.FLASH_MODEL), 1)
                self.assertEqual(router._cpu_inflight, 0)
            self.assertIsNone(router.gpu_busy_with(router.MODELS["deep"]))

    def test_gpu_llm_slot_exception_rollback_clears_inflight_and_transitioning(self):
        # 1. Exception during handoff (_drain_sidecars_for_llm)
        with patch.object(router, "_drain_sidecars_for_llm", side_effect=RuntimeError("sidecar boom")):
            with self.assertRaises(RuntimeError):
                with router.gpu_llm_slot(router.MODELS["deep"], timeout=1.0):
                    self.fail("should not enter body on handoff failure")
        self.assertEqual(router._gpu_state["llm_inflight"], 0)
        self.assertFalse(router._gpu_state["transitioning"])
        self.assertEqual(router._model_inflight, {})

        # 2. Exception inside body + verify GPU slot is immediately re-acquirable
        with patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)):
            with self.assertRaises(ValueError):
                with router.gpu_llm_slot(router.MODELS["deep"], timeout=1.0):
                    raise ValueError("caller boom")
            self.assertEqual(router._gpu_state["llm_inflight"], 0)
            self.assertFalse(router._gpu_state["transitioning"])
            with router.gpu_llm_slot(router.MODELS["deep"], timeout=1.0):
                self.assertEqual(router._gpu_state["llm_inflight"], 1)

    def test_gpu_busy_redirects_everyday_auto_to_flash_but_keeps_coding_and_3d(self):
        models = {
            router.MODELS["fast"]: "not-loaded",
            router.MODELS["deep"]: "not-loaded",
            router.FLASH_MODEL: "loaded",
        }
        captured = []
        with patch.object(router, "lmstudio_models", return_value=models), \
             patch.object(router, "add_live_info", return_value=None), \
             patch.object(router, "gpu_busy_with", return_value="qwen-image-2.1"), \
             patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)):
            # Everyday auto -> redirected to Flash (CPU), no swap, notice attached
            with patch.object(router, "decide", return_value=("fast", "unified fast", False)):
                make_spy_handler(router, captured)._route(
                    "/v1/chat/completions",
                    "openai",
                    {"model": "auto", "messages": [{"role": "user", "content": "What is photosynthesis?"}]},
                )
            self.assertEqual(captured[-1]["tier"], "flash")
            self.assertEqual(captured[-1]["model"], router.FLASH_MODEL)
            self.assertFalse(captured[-1]["thinking"])
            self.assertFalse(captured[-1]["swap"])
            self.assertTrue(captured[-1]["entry"].get("_notice"))

            # Coding request -> stays on coding GPU model (waits for GPU, NOT redirected to Flash CPU)
            with patch.object(router, "decide", return_value=("think", "smart coding (logic_ui)", False)):
                make_spy_handler(router, captured)._route(
                    "/v1/chat/completions",
                    "openai",
                    {"model": "auto", "messages": [{"role": "user", "content": "Write a parser in Python"}]},
                )
            self.assertEqual(captured[-1]["tier"], "think")
            self.assertEqual(captured[-1]["model"], router.MODELS["code"])

            # 3D simulation request -> stays on deep GPU model (waits for GPU)
            with patch.object(router, "decide", return_value=("deep", "smart coding (3d_sim, 3D/simulation)", False)):
                make_spy_handler(router, captured)._route(
                    "/v1/chat/completions",
                    "openai",
                    {"model": "auto", "messages": [{"role": "user", "content": "Build a 3D solar system"}]},
                )
            self.assertEqual(captured[-1]["tier"], "deep")
            self.assertEqual(captured[-1]["model"], router.MODELS["deep"])


class TestWarmStayAndInternalFlags(unittest.TestCase):
    def setUp(self):
        clear_router_caches(router)

    def tearDown(self):
        clear_router_caches(router)

    def test_warm_stay_qwen4_with_owui_tools_vision_personal_and_cold_fallback(self):
        warm_models = {router.MODELS["deep"]: "loaded", router.MODELS["fast"]: "not-loaded"}
        cold_models = {router.MODELS["deep"]: "not-loaded", router.MODELS["fast"]: "not-loaded"}
        captured = []

        # Official FLASH_SAMPLING applied on non-thinking Qwen 4
        b_nt = {"model": "fast", "messages": [{"role": "user", "content": "Capital of Portugal?"}]}
        router.prepare_openai(b_nt, "fast", router.MODELS["deep"], False)
        self.assertEqual(b_nt["model"], router.MODELS["deep"])
        self.assertEqual(b_nt["reasoning_effort"], "none")
        self.assertEqual(b_nt["temperature"], 0.7)
        self.assertEqual(b_nt["top_p"], 0.8)
        self.assertEqual(b_nt["presence_penalty"], 1.5)

        with patch.object(router, "add_live_info", return_value=None), \
             patch.object(router, "gpu_busy_with", return_value=None), \
             patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)):
            # 1. Warm Qwen 4 + full OWUI tools -> stays warm on Qwen 4 non-thinking + warm-qwen4 badge
            with patch.object(router, "decide", return_value=("fast", "unified fast", False)), \
                 patch.object(router, "lmstudio_models", return_value=warm_models):
                make_spy_handler(router, captured, owui_stream=True)._route(
                    "/v1/chat/completions",
                    "openai",
                    {
                        "model": "auto",
                        "stream": True,
                        "tools": copy.deepcopy(OWUI_FULL_TOOLS),
                        "messages": [{"role": "user", "content": "What is the capital of Portugal?"}],
                    },
                )
            r1 = captured[-1]
            self.assertEqual((r1["tier"], r1["model"], r1["thinking"], r1["budget"], r1["swap"], r1["selected_model_id"]),
                             ("fast", router.MODELS["deep"], False, None, False, "warm-qwen4"))

            # 2. Warm Qwen 4 + uploaded image + analytical vision -> promotes to deep + thinking
            with patch.object(router, "decide", return_value=("fast", "image", False)), \
                 patch.object(router, "lmstudio_models", return_value=warm_models):
                make_spy_handler(router, captured, owui_stream=True)._route(
                    "/v1/chat/completions",
                    "openai",
                    {
                        "model": "auto",
                        "stream": True,
                        "tools": copy.deepcopy(OWUI_FULL_TOOLS),
                        "messages": [{"role": "user", "content": _img_content("Analyze this diagram and solve carefully")}],
                    },
                )
            r2 = captured[-1]
            self.assertEqual((r2["tier"], r2["model"], r2["thinking"], r2["budget"], r2["swap"], r2["selected_model_id"]),
                             ("deep", router.MODELS["deep"], True, router.DEEP_BUDGET, False, "deep"))

            # 3. Warm Qwen 4 + PERSONAL_OWUI_TOOLS_RE -> stays fast non-thinking and preserves personal tools
            mem_body = {
                "model": "auto",
                "stream": True,
                "tools": copy.deepcopy(OWUI_FULL_TOOLS),
                "messages": [{"role": "user", "content": "Think carefully and save to my memory that I prefer metric"}],
            }
            with patch.object(router, "decide", return_value=("fast", "unified fast", False)), \
                 patch.object(router, "lmstudio_models", return_value=warm_models):
                make_spy_handler(router, captured, owui_stream=True)._route("/v1/chat/completions", "openai", copy.deepcopy(mem_body))
            r3 = captured[-1]
            self.assertEqual((r3["tier"], r3["model"], r3["thinking"], r3["budget"], r3["swap"]),
                             ("fast", router.MODELS["deep"], False, None, False))
            fwd_cap = []
            make_spy_handler(router, fwd_cap, spy_dispatch=False)._dispatch(
                "/v1/chat/completions", "openai", copy.deepcopy(mem_body),
                "fast", router.MODELS["deep"], False, None, warm_models, {},
            )
            kept_tools = {t["function"]["name"] for t in fwd_cap[-1]["body"].get("tools") or []}
            self.assertIn("add_memory", kept_tools)

            # 4. Cold GPU auto everyday -> Gemma 4
            with patch.object(router, "decide", return_value=("fast", "unified fast", False)), \
                 patch.object(router, "lmstudio_models", return_value=cold_models):
                make_spy_handler(router, captured)._route(
                    "/v1/chat/completions", "openai",
                    {"model": "auto", "messages": [{"role": "user", "content": "Hello"}]},
                )
            self.assertEqual((captured[-1]["tier"], captured[-1]["model"], captured[-1]["thinking"]),
                             ("fast", router.MODELS["fast"], False))

            # 5. Forced fast even when Qwen 4 is loaded -> Gemma 4
            with patch.object(router, "decide", return_value=("fast", "forced", True)), \
                 patch.object(router, "lmstudio_models", return_value=warm_models):
                make_spy_handler(router, captured)._route(
                    "/v1/chat/completions", "openai",
                    {"model": "fast", "messages": [{"role": "user", "content": "Hello"}]},
                )
            self.assertEqual((captured[-1]["tier"], captured[-1]["model"], captured[-1]["thinking"]),
                             ("fast", router.MODELS["fast"], False))

    def test_all_seven_internal_flags_and_budgets(self):
        expected_budgets = {
            "_internal_vision_qa": 1024,
            "_internal_family_table": 8192,
            "_internal_advanced_deck": 6144,
            "_internal_deep_research": 8192,
            "_internal_smart_visuals": 4096,
            "_internal_repair": 3000,
        }
        all_seven = set(expected_budgets) | {"_internal_scene3d"}
        self.assertEqual(set(router._INTERNAL_FLAGS), all_seven)
        self.assertFalse(router.is_internal_call({}))
        for flag in all_seven:
            self.assertTrue(router.is_internal_call({flag: True}), flag)

        warm_models = {router.MODELS["deep"]: "loaded"}
        with patch.object(router, "lmstudio_models", return_value=warm_models), \
             patch.object(router, "add_live_info", return_value=None), \
             patch.object(router, "gpu_busy_with", return_value=None), \
             patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)):
            for flag, exp_budget in expected_budgets.items():
                cap = []
                make_spy_handler(router, cap)._route(
                    "/v1/chat/completions",
                    "openai",
                    {"model": "deep", flag: True, "messages": [{"role": "user", "content": "Run internal task"}]},
                )
                self.assertEqual(cap[-1]["model"], router.MODELS["deep"], flag)
                self.assertTrue(cap[-1]["thinking"], flag)
                self.assertEqual(cap[-1]["budget"], exp_budget, flag)

            cap_3d = []
            make_spy_handler(router, cap_3d)._route(
                "/v1/chat/completions",
                "openai",
                {"model": "deep", "_internal_scene3d": True, "messages": [{"role": "user", "content": "Build scene"}]},
            )
            self.assertEqual(cap_3d[-1]["model"], router.MODELS["deep"])
            self.assertEqual(cap_3d[-1]["budget"], router.DEEP_BUDGET)

        # _internal_vision_qa skips web search, coding briefs, HTML footer, and OWUI stream preamble
        vqa_body = {"model": "deep", "stream": True, "_internal_vision_qa": True,
                    "messages": [{"role": "user", "content": "Inspect this image"}]}
        self.assertIsNone(router.add_live_info(vqa_body, "openai", "deep", "forced", router.MODELS["deep"], warm_models))
        ent = {"reason": "forced by model name"}
        router.Handler._coding_brief(vqa_body, "deep", ent)
        self.assertNotIn("brief", ent)
        self.assertIsNone(router.Handler._html_footer_with_repair(vqa_body, "<html></html>", router.MODELS["deep"], {}))
        h = make_spy_handler(router, owui_stream=None, headers={"User-Agent": "Python/3.12 aiohttp/3.12"})
        self.assertFalse(h._is_openwebui_stream("openai", vqa_body))


class TestAliasesContextGemmaAndBriefs(unittest.TestCase):
    def setUp(self):
        clear_router_caches(router)

    def tearDown(self):
        clear_router_caches(router)

    def test_aliases_retired_redirects_missing_model_fallback_and_fit_context(self):
        msg = [{"role": "user", "content": "hi"}]
        t38, _, f38 = router.decide({"model": "qwen3.8-27b-gsq-rco", "messages": msg}, "openai")
        self.assertEqual((t38, f38), ("think", True))
        t36, _, f36 = router.decide({"model": "qwen3.6-35b-a3b", "messages": msg}, "openai")
        self.assertEqual((t36, f36), ("deep", True))
        tg4, _, fg4 = router.decide({"model": "google/gemma-4-12b-qat", "messages": msg}, "openai")
        self.assertEqual((tg4, fg4), ("fast", True))

        # Wave-5-proof flagship Qwen 4 alias contract (never calls plan("qwen4", ...) directly)
        models = {router.MODELS["deep"]: "loaded", router.MODELS["fast"]: "not-loaded"}
        tq4, _, fq4 = router.decide({"model": "qwen4", "messages": msg}, "openai")
        self.assertIn(tq4, ("deep", "qwen4"))
        self.assertTrue(fq4)
        q4_model, q4_think, q4_budget, _ = router.plan(tq4, models)
        self.assertEqual(q4_model, router.MODELS["deep"])
        self.assertTrue(q4_think)
        self.assertEqual(q4_budget, router.DEEP_BUDGET)

        # Missing-model fallbacks in plan()
        self.assertEqual(router.plan("deep", {router.MODELS["fast"]: "loaded"})[:3], (router.MODELS["fast"], False, None))
        self.assertEqual(router.plan("fast", {router.MODELS["deep"]: "loaded"})[:3], (router.MODELS["deep"], False, None))
        self.assertEqual(router.plan("3d", {router.MODELS["deep"]: "loaded"})[:3], (router.MODELS["deep"], True, None))
        self.assertEqual(router.plan("flash", {router.MODELS["fast"]: "loaded"})[:3], (router.MODELS["fast"], False, None))
        self.assertEqual(router.plan("background", {router.MODELS["deep"]: "loaded"})[:3], (router.MODELS["deep"], False, None))

        # Context fitting overflows fast -> deep and flash -> fast (and base64 image does NOT falsely overflow fast)
        huge_fast = {"messages": [{"role": "user", "content": "a" * (router.CONTEXT_WINDOW["fast"] * 4)}]}
        self.assertEqual(router.fit_context(huge_fast, "fast", "auto")[0], "deep")
        huge_flash = {"messages": [{"role": "user", "content": "a" * (router.CONTEXT_WINDOW["flash"] * 4)}]}
        self.assertEqual(router.fit_context(huge_flash, "flash", "auto")[0], "fast")
        small = {"messages": msg}
        self.assertEqual(router.fit_context(small, "fast", "auto")[0], "fast")
        b64_img = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + ("A" * 900_000)}},
        ]}]}
        self.assertLess(router.estimate_tokens(b64_img), 5000)
        self.assertEqual(router.fit_context(b64_img, "fast", "image")[0], "fast")

        # 262K Qwen 4 contract: no obsolete 38K coding-agent overflow; local-think & local-code stay on their tier
        self.assertFalse(hasattr(router, "AGENT_PRO_OVERFLOW_TOKENS"))
        self.assertEqual(router.CONTEXT_WINDOW["code"], 262144)
        self.assertEqual(router.CONTEXT_WINDOW["think"], 262144)
        self.assertEqual(router.CONTEXT_WINDOW["deep"], 262144)
        large_agent_text = "x" * (50000 * 4)
        self.assertEqual(
            router.decide({"model": "local-think", "tools": AGENT_TOOLS,
                           "messages": [{"role": "user", "content": large_agent_text}]}, "openai")[0],
            "think",
        )
        self.assertEqual(
            router.decide({"model": "local-code", "tools": [{"name": "Edit", "input_schema": {"type": "object"}}],
                           "messages": [{"role": "user", "content": large_agent_text}]}, "anthropic")[0],
            "code",
        )

    def test_gemma_opt_in_thinking_and_structured_response_format(self):
        schema_rf = {"type": "json_schema", "json_schema": {"name": "s", "schema": {}}}
        self.assertTrue(router.has_structured_response_format({"response_format": schema_rf}))
        self.assertTrue(router.has_structured_response_format({"response_format": {"type": "json_object"}}))
        self.assertFalse(router.has_structured_response_format({"response_format": {"type": "text"}}))
        self.assertFalse(router.has_structured_response_format({}))

        # prepare_openai: short structured call defaults reasoning_effort='none', explicit effort preserved
        b_short = {"model": "think", "response_format": schema_rf, "max_tokens": 512,
                   "messages": [{"role": "user", "content": "Extract"}]}
        router.prepare_openai(b_short, "think", router.MODELS["code"], True)
        self.assertEqual(b_short.get("reasoning_effort"), "none")

        b_explicit = {"model": "think", "response_format": schema_rf, "max_tokens": 512, "reasoning_effort": "medium",
                      "messages": [{"role": "user", "content": "Extract"}]}
        router.prepare_openai(b_explicit, "think", router.MODELS["code"], True)
        self.assertEqual(b_explicit.get("reasoning_effort"), "medium")

        # Gemma opt-in thinking floor (>= GEMMA_THINK_MIN_MAX_TOKENS) vs suppressed with response_format
        b_gemma = {"model": "fast", "max_tokens": 500, "messages": [{"role": "user", "content": "Solve diagram"}]}
        router.prepare_openai(b_gemma, "fast", router.MODELS["fast"], True)
        self.assertNotIn("reasoning_effort", b_gemma)
        self.assertGreaterEqual(b_gemma["max_tokens"], router.GEMMA_THINK_MIN_MAX_TOKENS)

        b_gemma_rf = {"model": "fast", "max_tokens": 500, "response_format": {"type": "json_object"},
                      "messages": [{"role": "user", "content": "Solve diagram"}]}
        router.prepare_openai(b_gemma_rf, "fast", router.MODELS["fast"], True)
        self.assertEqual(b_gemma_rf["max_tokens"], 500)

        # _route on Gemma: analytical vision / explicit think enables thinking; OCR & response_format keep thinking off
        cold_models = {router.MODELS["fast"]: "loaded", router.MODELS["deep"]: "not-loaded"}
        cap = []
        with patch.object(router, "lmstudio_models", return_value=cold_models), \
             patch.object(router, "add_live_info", return_value=None), \
             patch.object(router, "gpu_busy_with", return_value=None), \
             patch.object(router.comfy_images, "status", return_value=(0, 0)), \
             patch.object(router.voice_tts, "status", return_value=(None, 0)):
            make_spy_handler(router, cap)._route(
                "/v1/chat/completions", "openai",
                {"model": "fast", "messages": [{"role": "user", "content": _img_content("Solve the equation in this diagram")}]},
            )
            self.assertEqual((cap[-1]["model"], cap[-1]["thinking"], cap[-1]["budget"]), (router.MODELS["fast"], True, None))

            make_spy_handler(router, cap)._route(
                "/v1/chat/completions", "openai",
                {"model": "fast", "messages": [{"role": "user", "content": _img_content("Extract receipt items to markdown")}]},
            )
            self.assertFalse(cap[-1]["thinking"])

            make_spy_handler(router, cap)._route(
                "/v1/chat/completions", "openai",
                {"model": "fast", "messages": [{"role": "user", "content": "Please think step by step about this"}]},
            )
            self.assertTrue(cap[-1]["thinking"])

            make_spy_handler(router, cap)._route(
                "/v1/chat/completions", "openai",
                {"model": "fast", "response_format": schema_rf,
                 "messages": [{"role": "user", "content": "Please think step by step and output JSON"}]},
            )
            self.assertFalse(cap[-1]["thinking"])

    def test_coding_brief_modes_html_surgical_merge_and_add_live_info_skips(self):
        # 1. _coding_brief modes
        oc_body = {"messages": [{"role": "user", "content": "build cli"}], "tools": AGENT_TOOLS}
        ent_oc = {"reason": "coding agent"}
        router.Handler._coding_brief(oc_body, "think", ent_oc)
        self.assertNotIn("brief", ent_oc)
        self.assertEqual(len(oc_body["messages"]), 1)

        d3_body = {"messages": [{"role": "user", "content": "Build a 3D checkers game in Three.js"}]}
        ent_3d = {"reason": "smart coding (3d_sim, 3D/simulation)"}
        router.Handler._coding_brief(d3_body, "deep", ent_3d)
        self.assertEqual(ent_3d.get("brief"), "complete files")
        sys_3d = d3_body["messages"][0]["content"]
        self.assertIn("three.module.min.js", sys_3d)
        self.assertIn("COMPLETE files", sys_3d)

        long_html = "<!DOCTYPE html>\n<html><body>\n" + "\n".join(f"<div>line {i}</div>" for i in range(410)) + "\n</body></html>"
        long_body = {
            "messages": [
                {"role": "user", "content": "Make a dashboard"},
                {"role": "assistant", "content": f"```html\n{long_html}\n```"},
                {"role": "user", "content": "Change line 200 text"},
            ]
        }
        ent_long = {"reason": "follow-up in a chat that already holds code"}
        router.Handler._coding_brief(long_body, "think", ent_long)
        self.assertIn("surgical patch", ent_long.get("brief", ""))
        self.assertIn("<<<<<<< SEARCH", long_body["messages"][0]["content"])

        q_body = {"messages": [{"role": "user", "content": "What regex matches digits?"}]}
        ent_q = {"reason": "quick code Q&A"}
        router.Handler._coding_brief(q_body, "fast", ent_q)
        self.assertNotIn("brief", ent_q)

        # 2. html_files.apply_search_replace & numbered_error_excerpts
        lines = ["<!DOCTYPE html>", "<html><body><script>", "  const itemA = 1;"]
        lines += [f"  const v{i} = {i};" for i in range(410)]
        lines += ["  const itemA = 2;", "</script></body></html>"]
        base = "\n".join(lines)
        exc = html_files.numbered_error_excerpts(base, ["SyntaxError: Identifier 'itemA' has already been declared"])
        self.assertIn("itemA = 1", exc)
        self.assertIn("itemA = 2", exc)
        self.assertLess(len(exc), 4000)

        patch_txt = "Fix:\n<<<<<<< SEARCH\nconst itemA = 2;\n=======\n  const itemB = 2;\n>>>>>>> REPLACE"
        merged, applied, total = html_files.apply_search_replace(base, patch_txt)
        self.assertEqual((applied, total), (1, 1))
        self.assertIn("const itemB = 2;", merged)
        self.assertEqual(merged.count("const itemA"), 1)
        self.assertEqual(html_files.apply_search_replace(base, "<<<<<<< SEARCH\nnonexistent\n=======\nx\n>>>>>>> REPLACE"), (None, 0, 1))

        # 3. add_live_info skips coding & vision prompts unless _WEB_COMPARE_RE or explicit web
        with patch.object(router, "classify_unified", side_effect=AssertionError("must not call classifier")):
            self.assertIsNone(
                router.add_live_info(
                    {"model": "fast", "messages": [{"role": "user", "content": "Write a Python script for a timer today"}]},
                    "openai", "fast", "forced",
                )
            )
            self.assertIsNone(
                router.add_live_info(
                    {"model": "fast", "messages": [{"role": "user", "content": _img_content("Analyze this table today?")}]},
                    "openai", "fast", "forced",
                )
            )

        no_web = {
            "tools": (), "route": "fast", "tier": "fast", "shape": "chat", "domain": "",
            "web": False, "weather": False, "place": "", "query": "", "ms": 1, "source": "unified",
        }
        with patch.object(router, "classify_unified", return_value=no_web) as mock_cu:
            res_cmp = router.add_live_info(
                {"model": "fast", "messages": [{"role": "user", "content": "Compare Qwen 4 vs Claude 4 benchmarks"}]},
                "openai", "fast", "forced",
            )
            self.assertIsInstance(res_cmp, dict)
            self.assertEqual(mock_cu.call_count, 1)

            res_vis_web = router.add_live_info(
                {"model": "fast", "messages": [{"role": "user", "content": _img_content("Search the web for this camera model")}]},
                "openai", "fast", "forced",
            )
            self.assertIsInstance(res_vis_web, dict)
            self.assertEqual(mock_cu.call_count, 2)


class TestEnsureCpuModelsFastPath(unittest.TestCase):
    def setUp(self):
        self._saved_verified = set(router._cpu_manual_verified)
        router._cpu_manual_verified.clear()

    def tearDown(self):
        router._cpu_manual_verified.clear()
        router._cpu_manual_verified.update(self._saved_verified)

    def _good_ps_entry(self, ident):
        return {"identifier": ident, "path": router.CPU_LOAD[ident][2], "ttlMs": None, "status": "idle"}

    def test_startup_verifies_manual_models_and_steady_state_skips_lms(self):
        good_ps = [self._good_ps_entry(ident) for ident in router.CPU_LOAD]
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout=json.dumps(good_ps), stderr=""))
        with patch.object(router.subprocess, "run", mock_run), patch.object(router, "log"):
            router.ensure_cpu_models("startup")
        self.assertEqual(router._cpu_manual_verified, set(router.CPU_LOAD))
        self.assertEqual(mock_run.call_count, 1)

        # Steady-state tick uses HTTP /api/v0/models with ZERO lms spawns
        with patch.object(router, "_http_loaded_model_ids", return_value=set(router.CPU_LOAD)) as mock_http, \
             patch.object(router.subprocess, "run", side_effect=AssertionError("lms must not spawn")):
            router.ensure_cpu_models("check")
        self.assertEqual(mock_http.call_count, 1)

    def test_startup_rejects_wrong_gguf_and_jit_ttl_and_recovers_missing_model(self):
        idents = list(router.CPU_LOAD)
        bad_ps = [
            {"identifier": idents[0], "path": router.CPU_LOAD[idents[0]][2], "ttlMs": 3600000, "status": "idle"},
            {"identifier": idents[1], "path": "wrong/other-quant.gguf", "ttlMs": None, "status": "idle"},
        ]
        good_ps = [self._good_ps_entry(ident) for ident in idents]
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[1:3] == ["ps", "--json"]:
                payload = bad_ps if sum(1 for c in calls if c[1:3] == ["ps", "--json"]) == 1 else good_ps
                return MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.object(router.subprocess, "run", side_effect=fake_run), patch.object(router, "log"):
            router.ensure_cpu_models("startup")

        self.assertEqual(router._cpu_manual_verified, set(idents))
        load_cmds = [c for c in calls if len(c) > 1 and c[1] == "load"]
        unload_cmds = [c for c in calls if len(c) > 1 and c[1] == "unload"]
        self.assertEqual(len(unload_cmds), 2)
        self.assertEqual(len(load_cmds), 2)
        self.assertTrue(all("--gpu" in c and "off" in c for c in load_cmds))

        # Missing model on steady-state tick triggers recovery for ONLY the missing model
        missing_ident = idents[1]
        present_ident = idents[0]
        rec_calls = []

        def fake_recovery(cmd, **kw):
            rec_calls.append(cmd)
            if cmd[1:3] == ["ps", "--json"]:
                first = sum(1 for c in rec_calls if c[1:3] == ["ps", "--json"]) == 1
                payload = [self._good_ps_entry(present_ident)] if first else good_ps
                return MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.object(router, "_http_loaded_model_ids", return_value={present_ident}), \
             patch.object(router.subprocess, "run", side_effect=fake_recovery), \
             patch.object(router, "log"):
            router.ensure_cpu_models("check")

        rec_loads = [c for c in rec_calls if len(c) > 1 and c[1] == "load"]
        self.assertEqual(len(rec_loads), 1)
        self.assertIn(missing_ident, rec_loads[0])
        self.assertIn(missing_ident, router._cpu_manual_verified)

    def test_post_load_wrong_gguf_is_unloaded_and_not_verified(self):
        idents = list(router.CPU_LOAD)
        wrong_after = [
            self._good_ps_entry(idents[0]),
            {"identifier": idents[1], "path": "wrong/fuzzy-matched.gguf", "ttlMs": None, "status": "idle"},
        ]
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[1:3] == ["ps", "--json"]:
                first = sum(1 for c in calls if c[1:3] == ["ps", "--json"]) == 1
                payload = [self._good_ps_entry(idents[0])] if first else wrong_after
                return MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch.object(router.subprocess, "run", side_effect=fake_run), patch.object(router, "log"):
            router.ensure_cpu_models("startup")

        self.assertIn(idents[0], router._cpu_manual_verified)
        self.assertNotIn(idents[1], router._cpu_manual_verified)
        unloads = [c for c in calls if len(c) > 2 and c[1] == "unload" and c[2] == idents[1]]
        self.assertEqual(len(unloads), 1)


class TestWave61HardeningContracts(unittest.TestCase):
    def _reset_gpu(self):
        clear_router_caches(router)
        with router._gpu:
            router._gpu_state.update(llm_inflight=0, image_busy=False, comfy_dirty=False, voice_busy=False, voice_dirty=False, transitioning=False)
            router._model_inflight.clear()
            router._cpu_inflight = 0
            router._cpu_model_inflight.clear()

    def setUp(self):
        self._reset_gpu()

    def tearDown(self):
        self._reset_gpu()

    def test_postprocess_unified_route_matrix(self):
        import router_protocol

        wq = MagicMock(return_value="cleaned query")
        avail = ("search_emails", "read_email_thread", "generate_slides", "inspect_slides")
        cases = [
            # (raw_out, txt, avail, expect_route, expect_tools, expect_web)
            ({"tools": ["search_emails"], "route": "fast", "web": True, "weather": False, "place": "", "query": "x"},
             "Check my unread emails", avail, "deep", ("read_email_thread", "search_emails"), False),
            ({"tools": ["generate_slides"], "route": "deep", "web": False, "weather": False, "place": "", "query": ""},
             "Write python-pptx code to draw a chart", avail, "code_chat", (), False),
            ({"tools": [], "route": "code_quick", "web": False, "weather": False, "place": "", "query": ""},
             "Prove that sqrt(2) is irrational", (), "deep", (), False),
            ({"tools": [], "route": "code_opencode", "web": False, "weather": False, "place": "", "query": ""},
             "Build a single-file HTML5 canvas Tetris app", (), "code_chat", (), False),
            ({"tools": [], "route": "code_chat", "web": False, "weather": False, "place": "", "query": ""},
             "Create a multi-file Python CLI package with pytest tests", (), "code_opencode", (), False),
            ({"tools": [], "route": "code_chat", "web": False, "weather": False, "place": "", "query": ""},
             "How do I reverse a Python list in place?", (), "code_quick", (), False),
            ({"tools": [], "route": "fast", "web": False, "weather": False, "place": "", "query": ""},
             "Who is the current prime minister of France?", (), "fast", (), True),
            ({"tools": [], "route": "fast", "web": False, "weather": True, "place": "London", "query": ""},
             "Weather in London tomorrow", (), "fast", (), True),
            ({"tools": [], "route": "fast", "web": True, "weather": False, "place": "", "query": "bitcoin price"},
             "Build a dashboard of the latest bitcoin prices", (), "code_chat", (), False),
            ({"tools": [], "route": "code_opencode", "web": False, "weather": False, "place": "", "query": ""},
             "Crée une page HTML autonome de minuteur Pomodoro avec sons", (), "code_chat", (), False),
            ({"tools": [], "route": "code_chat", "web": False, "weather": False, "place": "", "query": ""},
             "Comment trier un dictionnaire Python par valeur ?", (), "code_quick", (), False),
        ]
        for raw, txt, av, exp_route, exp_tools, exp_web in cases:
            with self.subTest(txt=txt):
                res = router_protocol.postprocess_unified_route(
                    raw, txt, txt, [{"role": "user", "content": txt}], av, list(av), "", 12, wq,
                )
                self.assertEqual((res["route"], res["tools"], res["web"]), (exp_route, exp_tools, exp_web))

    def test_classifier_failure_paths_gpu_busy_timeout_and_comfy_free(self):
        unavail = {"tools": (), "route": "fast", "tier": "fast", "shape": "chat", "domain": "",
                   "web": False, "weather": False, "place": "", "query": "", "ms": 0, "source": "unavailable:timeout"}
        body_day = {"model": "auto", "messages": [{"role": "user", "content": "What is the capital of Portugal?"}]}
        body_code = {"model": "auto", "messages": [{"role": "user", "content": "Write a Python script to parse JSON"}]}

        # 1. Classifier timeout when GPU busy -> everyday falls back to 'fast' (CPU Flash); coding/idle stay 'think'
        with patch.object(router, "classify_unified", return_value=unavail), \
             patch.object(router, "gpu_busy_with", return_value="qwen-image-2.1"):
            self.assertEqual(router.decide(body_day, "openai")[0], "fast")
            self.assertEqual(router.decide(body_code, "openai")[0], "think")
        with patch.object(router, "classify_unified", return_value=unavail), \
             patch.object(router, "gpu_busy_with", return_value=None):
            self.assertEqual(router.decide(body_day, "openai")[0], "think")

        # 2. Classifier failure in add_live_info STILL runs recency / force web backstop
        recency_body = {"model": "auto", "messages": [{"role": "user", "content": "What are the latest news headlines today?"}]}
        plain_body = {"model": "auto", "messages": [{"role": "user", "content": "Explain photosynthesis briefly"}]}
        with patch.object(router, "classify_unified", return_value=unavail), \
             patch.object(router.web_search, "has_key", return_value=True), \
             patch.object(router.web_search, "lookup", return_value=("WEB_BLOCK", {"web": "yes"})) as m_lookup:
            info_rec = router.add_live_info(recency_body, "openai", "fast", "r", router.MODELS["fast"])
            self.assertTrue(m_lookup.called)
            self.assertIn("backstop", info_rec.get("web", ""))
            m_lookup.reset_mock()
            info_plain = router.add_live_info(plain_body, "openai", "fast", "r", router.MODELS["fast"])
            self.assertFalse(m_lookup.called)
            self.assertIn("decision failed", info_plain.get("web", ""))

        # 3. Dedicated GpuBusyTimeout vs socket.timeout
        with router._gpu:
            router._gpu_state["image_busy"] = True
        with self.assertRaises(router.GpuBusyTimeout):
            with router.gpu_llm_slot("m-a", timeout=0.05):
                pass
        self.assertFalse(isinstance(TimeoutError("socket timed out"), router.GpuBusyTimeout))

        # 4. comfy_images.free() polls /system_stats until held VRAM drops below hold_mb
        seq = iter([(0, 4200), (0, 2100), (0, 120)])
        with patch.object(router.comfy_images, "_post", return_value=b""), \
             patch.object(router.comfy_images, "status", side_effect=lambda: next(seq)), \
             patch.object(router.comfy_images.time, "sleep") as m_sleep:
            self.assertTrue(router.comfy_images.free(wait_s=5.0, hold_mb=600))
            self.assertEqual(m_sleep.call_count, 2)

        # 5. Classifier failure cooldown: only ONE upstream call across /route-check + decide() + add_live_info()
        clear_router_caches(router)
        with patch.object(router, "_lmstudio_chat_call", side_effect=TimeoutError("cpu busy")) as m_llm, \
             patch.object(router, "gpu_busy_with", return_value="qwen-image-2.1"), \
             patch.object(router.web_search, "has_key", return_value=True), \
             patch.object(router.web_search, "lookup", return_value=("WEB", {"web": "yes"})):
            u1 = router.classify_unified(recency_body, include_tools=False)
            t2, _, _ = router.decide(recency_body, "openai")
            w3 = router.add_live_info(recency_body, "openai", t2, "r", router.MODELS["fast"])
            self.assertEqual(m_llm.call_count, 1, "Failing turn must not retry classifier 3x")
            self.assertTrue(u1["source"].startswith("unavailable:"))
            self.assertEqual(t2, "fast")
            self.assertIn("backstop", w3.get("web", ""))

        # One-off bad JSON (ValueError) caches ONLY for that same prompt (1 call/turn) without tripping global cooldown
        clear_router_caches(router)
        with patch.object(router, "_lmstudio_chat_call", side_effect=ValueError("bad json")) as m_bad:
            u_bad1 = router.classify_unified(recency_body, include_tools=False)
            u_bad2 = router.classify_unified(recency_body, include_tools=False)
            self.assertEqual((u_bad1["source"], u_bad2["source"]), ("unavailable:ValueError", "unavailable:ValueError"))
            self.assertEqual(m_bad.call_count, 1)
            self.assertEqual(router._unified_unhealthy[0], 0.0)
            router.classify_unified(plain_body, include_tools=False)
            self.assertEqual(m_bad.call_count, 2, "Different prompt must still call classifier after one-off ValueError")


if __name__ == "__main__":
    unittest.main()
