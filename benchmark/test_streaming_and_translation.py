"""Offline unittest suite for OpenAI<->Anthropic translation, empty-after-<think> recovery,
parallel tool-call dedup/loop-breaker, thinking_loops locality, tok/s guards, OpenAI _forward
streaming hardening, and ephemeral-port token_ledger accounting.
"""
import contextlib
import csv
import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

_BENCH_DIR = str(Path(__file__).resolve().parent)
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from _test_helpers import (  # noqa: E402
    FakeHTTPConn,
    clear_router_caches,
    ephemeral_port,
    make_spy_handler,
    wait_until,
)
import northcua_harness  # noqa: E402
import router            # noqa: E402
import token_ledger      # noqa: E402

SAMPLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
]


def _sse_bytes(events):
    return "".join(f"data: {json.dumps(ev)}\n\n" for ev in events).encode("utf-8")


class TestTranslationAndRecovery(unittest.TestCase):
    def test_openai_to_anthropic_tools_roundtrip_and_edge_cases(self):
        body = {
            "model": "local-think",
            "stream": True,
            "tools": SAMPLE_TOOLS,
            "temperature": None,
            "top_p": None,
            "top_k": None,
            "stop": ["", ""],
            "messages": [
                {"role": "system", "content": None},
                {"role": "system", "content": "Agent system prompt"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Create app.py"},
                        {"type": "image_url", "image_url": "data:image/png;base64,AAAA"},
                    ],
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "write", "arguments": '{"path":"app.py","content":"x=1"}'}},
                        {"id": "call_2", "type": "function", "function": {"name": "bash", "arguments": '{"command":"pytest"}'}},
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                {"role": "tool", "tool_call_id": "call_2", "content": "1 passed"},
            ],
        }
        ab = router.openai_to_anthropic(body, router.MODELS["code"], router.AGENT_THINK_BUDGET)
        self.assertEqual(ab["thinking"], {"type": "enabled", "budget_tokens": router.AGENT_THINK_BUDGET})
        self.assertEqual(ab["system"], "Agent system prompt")
        for omitted in ("temperature", "top_p", "top_k", "stop_sequences"):
            self.assertNotIn(omitted, ab)
        self.assertEqual(len(ab["tools"]), 2)
        self.assertEqual(ab["tools"][0]["name"], "bash")
        self.assertIn("input_schema", ab["tools"][0])
        self.assertEqual([m["role"] for m in ab["messages"]], ["user", "assistant", "user"])
        self.assertEqual(ab["messages"][0]["content"][1]["type"], "image")
        self.assertEqual(ab["messages"][0]["content"][1]["source"]["type"], "base64")
        tu = ab["messages"][1]["content"]
        self.assertEqual([b["type"] for b in tu], ["tool_use", "tool_use"])
        self.assertEqual(tu[0]["input"], {"path": "app.py", "content": "x=1"})
        tr = ab["messages"][2]["content"]
        self.assertEqual([b["type"] for b in tr], ["tool_result", "tool_result"])
        self.assertEqual([b["tool_use_id"] for b in tr], ["call_1", "call_2"])

        # Non-empty stop list emits stop_sequences; dropped tools fall back cleanly
        dropped = router.openai_to_anthropic({
            "model": "think",
            "stream": False,
            "stop": ["END", ""],
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "foo", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "bar"},
            ],
        }, router.MODELS["code"], 4000)
        self.assertNotIn("tools", dropped)
        self.assertEqual(dropped["stop_sequences"], ["END"])
        self.assertIn("[called tools: foo]", str(dropped["messages"][1]["content"]))
        self.assertIn("[tool result]", str(dropped["messages"][2]["content"]))

    def test_anthropic_to_openai_tool_calls_and_empty_after_think_recovery(self):
        # 1. Standard thinking + text + tool_use conversion
        anth = {
            "content": [
                {"type": "thinking", "thinking": "Inspect directory."},
                {"type": "text", "text": "Checking files."},
                {"type": "tool_use", "id": "toolu_99", "name": "bash", "input": {"command": "ls"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 120, "output_tokens": 45},
        }
        oai = router.anthropic_to_openai(anth, router.MODELS["code"])
        ch = oai["choices"][0]
        self.assertEqual(ch["finish_reason"], "tool_calls")
        self.assertEqual(ch["message"]["reasoning_content"], "Inspect directory.")
        self.assertEqual(ch["message"]["content"], "Checking files.")
        self.assertEqual(ch["message"]["tool_calls"][0]["id"], "toolu_99")
        self.assertEqual(json.loads(ch["message"]["tool_calls"][0]["function"]["arguments"]), {"command": "ls"})
        self.assertEqual(oai["usage"], {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165})

        # 2. Non-stream empty-after-<think> recovery (no text, no tool_use -> recovers thinking)
        only_think = {
            "content": [{"type": "thinking", "thinking": "  The final answer is 42.  "}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 30, "output_tokens": 12},
        }
        rec = router.anthropic_to_openai(only_think, router.MODELS["deep"])
        self.assertEqual(rec["choices"][0]["message"]["content"], "The final answer is 42.")
        self.assertEqual(rec["choices"][0]["finish_reason"], "stop")

        # Negative guard: thinking + tool_use (no text) must keep content=None
        think_tool = {
            "content": [
                {"type": "thinking", "thinking": "Calling tool"},
                {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "pwd"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 10},
        }
        rec_t = router.anthropic_to_openai(think_tool, router.MODELS["deep"])
        self.assertIsNone(rec_t["choices"][0]["message"]["content"])

    def test_streaming_forward_translated_empty_after_think_recovery(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 88}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Step 1: 6 * 7 = 42."}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 18}},
            {"type": "message_stop"},
        ]
        h = make_spy_handler(router)
        entry = {"tier": "deep", "asked": "deep"}
        body = {"model": "deep", "stream": True, "messages": [{"role": "user", "content": "6 * 7?"}]}
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(_sse_bytes(events))), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router.northcua_harness, "_close_http_conn", lambda c: None), \
             patch.object(router, "log"):
            h._forward_translated(body, router.MODELS["deep"], 4096, entry)

        ev_list = h.wfile.sse_events()
        content_txt = "".join((c["choices"][0]["delta"].get("content") or "") for c in ev_list if c.get("choices"))
        reasoning_txt = "".join((c["choices"][0]["delta"].get("reasoning_content") or "") for c in ev_list if c.get("choices"))
        finishes = [c["choices"][0]["finish_reason"] for c in ev_list if c.get("choices") and c["choices"][0].get("finish_reason")]
        self.assertEqual(reasoning_txt, "Step 1: 6 * 7 = 42.")
        self.assertIn("Step 1: 6 * 7 = 42.", content_txt)
        self.assertEqual(finishes, ["stop"])
        self.assertEqual(h.wfile.done_count(), 1)
        self.assertTrue(h.recorded[-1]["entry"].get("recovered_from_thinking"))


class TestLoopGuardsAndUsageStats(unittest.TestCase):
    def test_canonical_tool_sig_dedup_and_streaming_loop_cut(self):
        self.assertEqual(
            router._canonical_tool_sig("read_email_thread", '{"a": 1, "b": 2}'),
            router._canonical_tool_sig("read_email_thread", '{"b":2,"a":1}'),
        )
        self.assertNotEqual(
            router._canonical_tool_sig("read_email_thread", '{"a": 1}'),
            router._canonical_tool_sig("read_email_thread", '{"a": 2}'),
        )

        # Non-streaming dedup + max_tool_calls=6 cap
        blocks = [
            {"type": "tool_use", "id": f"tu_{r}_{k}", "name": "read_email_thread", "input": {"thread_id": f"th_{k:02d}"}}
            for r in range(3) for k in range(1, 11)
        ]
        oai = router.anthropic_to_openai(
            {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 100, "output_tokens": 200}},
            router.MODELS["deep"],
            max_tool_calls=6,
        )
        tcs = oai["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(tcs), 6)
        self.assertEqual([json.loads(tc["function"]["arguments"])["thread_id"] for tc in tcs], [f"th_{k:02d}" for k in range(1, 7)])

        # Streaming _forward_translated drops duplicate parallel tool calls and cuts runaway loop
        sse_events = [{"type": "message_start", "message": {"usage": {"input_tokens": 500}}}]
        for bidx, tid in enumerate(["th_01", "th_02", "th_03", "th_01", "th_02", "th_03"], start=1):
            sse_events.extend([
                {"type": "content_block_start", "index": bidx,
                 "content_block": {"type": "tool_use", "id": f"call_{bidx}", "name": "read_email_thread", "input": {}}},
                {"type": "content_block_delta", "index": bidx,
                 "delta": {"type": "input_json_delta", "partial_json": json.dumps({"thread_id": tid})}},
                {"type": "content_block_stop", "index": bidx},
            ])
        h = make_spy_handler(router)
        entry = {"tier": "deep", "asked": "auto", "_owui_stream": True}
        body = {
            "model": router.MODELS["deep"],
            "stream": True,
            "messages": [{"role": "user", "content": "check emails"}],
            "tools": [{"type": "function", "function": {"name": "read_email_thread", "parameters": {"type": "object", "properties": {}}}}],
        }
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(_sse_bytes(sse_events))), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router.northcua_harness, "_close_http_conn", lambda c: None), \
             patch.object(router, "log"):
            h._forward_translated(body, router.MODELS["deep"], 4096, entry)

        chunks = h.wfile.sse_events()
        emitted = [tc for ch in chunks for tc in (ch["choices"][0]["delta"].get("tool_calls") or []) if ch.get("choices")]
        finishes = [ch["choices"][0]["finish_reason"] for ch in chunks if ch.get("choices") and ch["choices"][0].get("finish_reason")]
        self.assertEqual([json.loads(tc["function"]["arguments"])["thread_id"] for tc in emitted], ["th_01", "th_02", "th_03"])
        self.assertEqual(finishes, ["tool_calls"])
        self.assertEqual(h.recorded[-1]["status"], 200)
        self.assertTrue(h.recorded[-1]["entry"].get("tool_loop_cut"))

        # Streaming max parallel cap (MAX_PARALLEL_TOOL_CALLS_OWUI) cuts 8 distinct calls at cap
        cap_n = router.MAX_PARALLEL_TOOL_CALLS_OWUI
        many_events = [{"type": "message_start", "message": {"usage": {"input_tokens": 200}}}]
        for bidx in range(1, cap_n + 3):
            many_events.extend([
                {"type": "content_block_start", "index": bidx,
                 "content_block": {"type": "tool_use", "id": f"c_{bidx}", "name": "read_email_thread", "input": {}}},
                {"type": "content_block_delta", "index": bidx,
                 "delta": {"type": "input_json_delta", "partial_json": json.dumps({"thread_id": f"th_{bidx:02d}"})}},
                {"type": "content_block_stop", "index": bidx},
            ])
        h_cap = make_spy_handler(router)
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(_sse_bytes(many_events))), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router.northcua_harness, "_close_http_conn", lambda c: None), \
             patch.object(router, "log"):
            h_cap._forward_translated(body, router.MODELS["deep"], 4096, {"tier": "deep", "asked": "auto", "_owui_stream": True})
        cap_calls = [tc for ch in h_cap.wfile.sse_events() for tc in (ch["choices"][0]["delta"].get("tool_calls") or []) if ch.get("choices")]
        self.assertEqual(len(cap_calls), cap_n)
        self.assertTrue(h_cap.recorded[-1]["entry"].get("tool_loop_cut"))

    def test_thinking_loops_locality_and_streaming_cutoff(self):
        block = ("Inspect hinge offset at line 601 and map grid coordinates carefully before editing node geometry. " * 5)[:420]
        genuine = "Start planning.\n" + (block * 8)
        self.assertTrue(router.thinking_loops(genuine))
        self.assertTrue(northcua_harness._step_thought_loops(genuine))

        draft = ("Checking rule compliance: confirm zero commas remain, count four paragraphs carefully, verify exact wording. " * 4)[:410]
        filler_a = "First pass brainstorm with unique phrasing alpha beta gamma delta epsilon zeta eta theta iota kappa.\n" * 28
        filler_b = "\nSecond pass structural rewrite with distinct vocabulary lambda mu nu xi omicron pi rho sigma tau.\n" * 30
        multi_pass = filler_a + draft + "\nAdjusting middle lines.\n" + draft + filler_b + draft + "\nEmitting clean final text."
        self.assertGreaterEqual(len(multi_pass), 6000)
        self.assertFalse(router.thinking_loops(multi_pass))
        self.assertFalse(northcua_harness._step_thought_loops(multi_pass))

        # Streaming _forward_translated aborts runaway thinking loop cleanly
        loop_events = [{"type": "message_start", "message": {"usage": {"input_tokens": 50}}}]
        for _ in range(10):
            loop_events.append({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": block}})
        h = make_spy_handler(router)
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(_sse_bytes(loop_events))), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router.northcua_harness, "_close_http_conn", lambda c: None), \
             patch.object(router, "log"):
            h._forward_translated(
                {"model": "deep", "stream": True, "messages": [{"role": "user", "content": "think"}]},
                router.MODELS["deep"], 4096, {"tier": "deep", "asked": "deep"},
            )
        self.assertEqual(h.recorded[-1]["status"], "stopped (thinking loop)")
        self.assertEqual(h.wfile.done_count(), 1)

    def test_build_usage_stats_buffered_guard_fast_stream_and_gen_ended(self):
        t0 = 10_000.0
        # 1. Buffered tool_use turn: 2907 tokens over 80s wall time emitted in last 0.05s
        ent_buf = {}
        u_buf = router._build_usage_stats(5000, 2907, t0 - 80.0, t0 - 0.05, ent_buf, ended=t0)
        self.assertGreaterEqual(ent_buf["tok_s"], 30.0)
        self.assertLessEqual(ent_buf["tok_s"], 40.0)
        self.assertEqual(u_buf["response_token/s"], ent_buf["tok_s"])
        self.assertEqual(u_buf["generation_time_s"], 80.0)

        # 2. Fast true streaming turn (1100 tokens over 10s gen after 2s TTFT) keeps TTFT-excluded speed
        ent_fast = {}
        u_fast = router._build_usage_stats(1000, 1100, t0 - 12.0, t0 - 10.0, ent_fast, ended=t0)
        self.assertEqual(ent_fast["tok_s"], 110.0)
        self.assertEqual(u_fast["generation_time_s"], 10.0)

        # 3. Explicit ended=gen_ended excludes downstream Chromium HTML-check delay
        ent_end = {}
        with patch.object(router.time, "time", return_value=t0 + 45.0):
            u_end = router._build_usage_stats(500, 400, t0 - 11.0, t0 - 10.0, ent_end, ended=t0)
        self.assertEqual(ent_end["tok_s"], 40.0)
        self.assertEqual(u_end["generation_time_s"], 10.0)


class TestOpenAIForwardHardening(unittest.TestCase):
    def test_forward_html_repair_hook_and_split_done_no_duplicate(self):
        # 1. Split `data: [DONE]` across TCP chunks + HTML repair hook runs once before [DONE]
        chunk1 = (
            'data: {"id":"1","choices":[{"index":0,"delta":{"content":"<!DOCTYPE html><html><body>Hi</body></html>"},"finish_reason":null}]}\n\n'
            'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":12}}\n\n'
            "data: [DO"
        ).encode("utf-8")
        chunk2 = b"NE]\n\n"
        repair_calls = []

        def fake_repair(body, text, model, entry, emit_fn=None, status_fn=None):
            repair_calls.append(text)
            return "\n\n[HTML_FOOTER_CHECKED]"

        h = make_spy_handler(router, html_footer_fn=fake_repair)
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(chunks=[chunk1, chunk2])), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router, "log"):
            h._forward(
                "/v1/chat/completions",
                {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "build page"}]},
                {"tier": "fast", "model": router.MODELS["fast"]},
            )
        txt = h.wfile.text()
        self.assertEqual(len(repair_calls), 1)
        self.assertIn("[HTML_FOOTER_CHECKED]", txt)
        self.assertEqual(h.wfile.done_count(), 1)
        self.assertLess(txt.index("[HTML_FOOTER_CHECKED]"), txt.index("data: [DONE]"))

        # 2. Split `data: [DONE]` at EOF without trailing newline also emits exactly one [DONE]
        eof_c1 = b'data: {"id":"2","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DO'
        eof_c2 = b"NE]"
        h2 = make_spy_handler(router)
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(chunks=[eof_c1, eof_c2])), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router, "log"):
            h2._forward(
                "/v1/chat/completions",
                {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                {"tier": "fast", "model": router.MODELS["fast"]},
            )
        self.assertEqual(h2.wfile.done_count(), 1)

        # 3. HTML repair hook is skipped when stream emitted tool_calls
        tc_sse = (
            'data: {"id":"3","choices":[{"index":0,"delta":{"content":"<html></html>","tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"f","arguments":"{}"}}]},"finish_reason":null}]}\n\n'
            'data: {"id":"3","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        h3 = make_spy_handler(router, html_footer_fn=lambda *a, **kw: self.fail("must skip HTML repair on tool_calls"))
        with patch.object(router.http.client, "HTTPConnection", return_value=FakeHTTPConn(tc_sse)), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router, "log"):
            h3._forward(
                "/v1/chat/completions",
                {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                {"tier": "fast", "model": router.MODELS["fast"]},
            )
        self.assertEqual(h3.wfile.done_count(), 1)

    def test_forward_4xx_after_sse_started_sends_framed_sse_error_json(self):
        err_body = json.dumps({"error": {"message": "context length exceeded"}}).encode("utf-8")
        conn = FakeHTTPConn(err_body, status=400, headers={"Content-Type": "application/json"})
        h = make_spy_handler(router, sse_started=True)
        with patch.object(router.http.client, "HTTPConnection", return_value=conn), \
             patch.object(router.northcua_harness, "socket_disconnected", return_value=False), \
             patch.object(router, "log"):
            h._forward(
                "/v1/chat/completions",
                {"model": "fast", "stream": True, "messages": [{"role": "user", "content": "too long"}]},
                {"tier": "fast", "model": router.MODELS["fast"]},
            )
        self.assertEqual(h.sent_responses, [])  # headers already sent; must not re-send HTTP status line
        self.assertTrue(h.close_connection)
        self.assertTrue(h.wfile.getvalue().endswith(b"0\r\n\r\n"))
        ev_list = h.wfile.sse_events()
        self.assertEqual(len(ev_list), 1)
        self.assertIn("error", ev_list[0])
        self.assertIn("context length exceeded", ev_list[0]["error"]["message"])
        self.assertEqual(h.wfile.done_count(), 1)


class _FakeLMStudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    loaded_models = ()

    def log_message(self, *args):
        pass

    def _send(self, obj, ctype="application/json"):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send({
            "data": [
                {"id": m, "type": "llm", "state": "loaded", "max_context_length": 65536, "loaded_context_length": 65536}
                for m in self.loaded_models
            ]
        })

    def _sse(self, events, slow=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for idx, ev in enumerate(events):
            data = ev if isinstance(ev, bytes) else b"data: " + json.dumps(ev).encode("utf-8") + b"\n\n"
            try:
                self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
                self.wfile.flush()
            except OSError:
                return
            if slow:
                time.sleep(0.002 if idx < 8 else 0.025)
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except OSError:
            pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        slow = "SLOW" in json.dumps(body.get("messages"))
        if self.path.startswith("/v1/chat/completions"):
            if not body.get("stream"):
                rf_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
                content = (
                    '{"tools": [], "route": "fast", "web": false, "weather": false, "place": "", "query": ""}'
                    if rf_name == "unified_route"
                    else '{"category": "fast", "web": false, "query": "", "weather": false}'
                )
                return self._send({
                    "id": "x", "object": "chat.completion", "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
                })
            n = 60 if slow else 3
            evs = [{"choices": [{"index": 0, "delta": {"content": "word "}, "finish_reason": None}]} for _ in range(n)]
            evs.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if (body.get("stream_options") or {}).get("include_usage"):
                evs.append({"choices": [], "usage": {"prompt_tokens": 101, "completion_tokens": 33, "total_tokens": 134}})
            evs.append(b"data: [DONE]\n\n")
            return self._sse(evs, slow=slow)
        if self.path.startswith("/v1/messages"):
            if not body.get("stream"):
                return self._send({
                    "id": "m", "type": "message", "role": "assistant", "model": body["model"],
                    "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 21, "output_tokens": 9},
                })
            evs = [
                {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                                                      "content": [], "usage": {"input_tokens": 202, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 44}},
                {"type": "message_stop"},
            ]
            return self._sse([b"event: " + e["type"].encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n" for e in evs])
        self.send_response(404)
        self.end_headers()


class _QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class TestTokenLedgerEphemeral(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ledger-ut-")
        cls._tmp_path = Path(cls._tmp.name)
        cls._orig_log = router.LOG_FILE
        cls._orig_ledger = token_ledger.LEDGER
        cls._orig_lm_port = router.LMSTUDIO_PORT

        _FakeLMStudioHandler.loaded_models = tuple(sorted(set(router.MODELS.values()) | {router.ROUTER_MODEL, "test-model"}))
        cls._srv_fake = _QuietHTTPServer(("127.0.0.1", ephemeral_port()), _FakeLMStudioHandler)
        cls._srv_router = _QuietHTTPServer(("127.0.0.1", ephemeral_port()), router.Handler)
        cls._fake_port = cls._srv_fake.server_address[1]
        cls._router_port = cls._srv_router.server_address[1]
        threading.Thread(target=cls._srv_fake.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        threading.Thread(target=cls._srv_router.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

        router.LOG_FILE = cls._tmp_path / "router.log"
        token_ledger.LEDGER = cls._tmp_path / "token-usage.csv"
        router.LMSTUDIO_PORT = cls._fake_port
        clear_router_caches(router)
        cls._p_comfy = patch.object(router.comfy_images, "status", return_value=(0, 0))
        cls._p_voice = patch.object(router.voice_tts, "status", return_value=(None, 0))
        cls._p_comfy.start()
        cls._p_voice.start()

    @classmethod
    def tearDownClass(cls):
        cls._p_comfy.stop()
        cls._p_voice.stop()
        for srv in (cls._srv_router, cls._srv_fake):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        router.LOG_FILE = cls._orig_log
        token_ledger.LEDGER = cls._orig_ledger
        router.LMSTUDIO_PORT = cls._orig_lm_port
        clear_router_caches(router)
        cls._tmp.cleanup()

    def setUp(self):
        clear_router_caches(router)
        if token_ledger.LEDGER.exists():
            token_ledger.LEDGER.unlink()

    def _post(self, path, body, ua="test-script/1.0", disconnect_after=None):
        conn = http.client.HTTPConnection("127.0.0.1", self._router_port, timeout=10)
        hdrs = {"Content-Type": "application/json", "User-Agent": ua, "Host": f"127.0.0.1:{self._router_port}"}
        if not disconnect_after:
            hdrs["Connection"] = "close"
        if path.startswith("/v1/messages"):
            hdrs["anthropic-version"] = "2023-06-01"
        conn.request("POST", path, json.dumps(body), hdrs)
        resp = conn.getresponse()
        if disconnect_after:
            resp.read(disconnect_after)
            conn.sock.close()
            conn.close()
            return None
        data = resp.read()
        conn.close()
        return data

    def _rows(self):
        if not token_ledger.LEDGER.exists():
            return []
        with token_ledger.LEDGER.open(newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def _assert_rows(self, expected):
        self.assertTrue(wait_until(lambda: len(self._rows()) >= len(expected), timeout=2.0, step=0.01))
        got = self._rows()
        self.assertEqual(len(got), len(expected), got)
        for row, exp in zip(got, expected):
            for k, v in exp.items():
                self.assertEqual(str(row.get(k)), str(v), f"mismatch on {k}: {row}")

    def test_1_openai_stream_and_nonstream_passthrough(self):
        msg = [{"role": "user", "content": "hi"}]
        self._post("/v1/chat/completions", {"model": "test-model", "stream": True, "messages": msg})
        self._assert_rows([{
            "source": "request", "door": "openai", "model": "test-model",
            "input_tokens": 101, "output_tokens": 33, "estimated": 0, "client": "test-script/1.0",
        }])
        token_ledger.LEDGER.unlink()
        self._post("/v1/chat/completions", {"model": "test-model", "messages": msg})
        self._assert_rows([{"source": "request", "input_tokens": 11, "output_tokens": 7, "estimated": 0}])

    def test_2_anthropic_stream_nonstream_and_translated_thinking(self):
        msg = [{"role": "user", "content": "ok"}]
        self._post(
            "/v1/messages",
            {"model": "local-fast", "stream": True, "max_tokens": 50, "messages": msg},
            ua="claude-cli/2.1.0 (external, cli)",
        )
        self._assert_rows([{
            "source": "request", "door": "anthropic", "client": "Claude Code",
            "input_tokens": 202, "output_tokens": 44, "estimated": 0,
        }])

        token_ledger.LEDGER.unlink()
        self._post("/v1/messages", {"model": "local-fast", "max_tokens": 50, "messages": msg})
        self._assert_rows([{"source": "request", "door": "anthropic", "input_tokens": 21, "output_tokens": 9, "estimated": 0}])

        token_ledger.LEDGER.unlink()
        self._post(
            "/v1/chat/completions",
            {"model": "think", "stream": True, "messages": msg},
            ua="Python/3.12 aiohttp/3.12.15",
        )
        self._assert_rows([{
            "source": "request", "client": "Open WebUI", "tier": "think",
            "door": "openai", "input_tokens": 202, "output_tokens": 44, "estimated": 0,
        }])

    def test_3_mid_stream_disconnect_partial_count(self):
        self._post(
            "/v1/chat/completions",
            {"model": "test-model", "stream": True, "messages": [{"role": "user", "content": "SLOW"}]},
            disconnect_after=600,
        )
        self.assertTrue(wait_until(lambda: len(self._rows()) >= 1, timeout=2.0, step=0.01))
        row = self._rows()[0]
        self.assertEqual(row["source"], "request")
        self.assertEqual(row["model"], "test-model")
        self.assertEqual(row["estimated"], "1")
        self.assertGreater(int(row["input_tokens"]), 0)
        self.assertGreater(int(row["output_tokens"]), 0)

    def test_4_auto_single_unified_route_internal_plus_request(self):
        self._post(
            "/v1/chat/completions",
            {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "what is the capital of france"}]},
        )
        self._assert_rows([
            {"source": "router internal", "client": "router", "tier": "unified route",
             "model": router.SEMANTIC_ROUTER_MODEL, "input_tokens": 11, "output_tokens": 7},
            {"source": "request", "door": "openai", "input_tokens": 101, "output_tokens": 33, "estimated": 0},
        ])

    def test_5_playwright_step_accounting_and_utf8_bom_csv_resilience(self):
        northcua_harness._count_step_tokens(
            "northcua-nano", {"prompt_tokens": 900, "completion_tokens": 120},
            [{"role": "user", "content": "x"}], "think", "answer", {}, time.time(),
        )
        northcua_harness._count_step_tokens(
            "northcua-nano", None, [{"role": "user", "content": "y" * 380}],
            "t" * 190, "a" * 190, {}, time.time(),
        )
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["source"], rows[0]["input_tokens"], rows[0]["output_tokens"], rows[0]["estimated"]),
                         ("browser loop", "900", "120", "0"))
        self.assertEqual((rows[1]["source"], rows[1]["estimated"], rows[1]["output_tokens"]),
                         ("browser loop", "1", "100"))

        # UTF-8 BOM CSV resilience in token_ledger._rows() and report()
        bom_csv = (
            "\ufeff" + ",".join(token_ledger.FIELDS) + "\n"
            "2026-12-08,10:00:00,request,Open WebUI,openai,deep,qwen4-35b-a3b,500,150,0,37.0,4.0,200,aiohttp/3.12\n"
        )
        token_ledger.LEDGER.write_bytes(bom_csv.encode("utf-8"))
        parsed = token_ledger._rows()
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["date"], "2026-12-08")
        self.assertEqual(parsed[0]["output_tokens"], "150")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            token_ledger.report(7)
        self.assertIn("qwen4-35b-a3b", buf.getvalue())

        # Anthropic cache token aggregation & client_name helper
        self.assertEqual(
            token_ledger.usage_counts({"input_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 5, "output_tokens": 7}),
            (35, 7),
        )
        self.assertEqual(token_ledger.client_name("opencode/1.0"), "OpenCode")
        self.assertEqual(token_ledger.client_name("Python/3.12 aiohttp/3.12"), "Open WebUI")
        self.assertEqual(token_ledger.client_name(""), "unknown")

    def test_6_anthropic_sse_error_frame_and_real_disconnect_watcher(self):
        # 1. Mid-stream error on Anthropic SSE emits `event: error` (never raw HTTP/1.1 status line)
        import socket as _sock

        h = router.Handler.__new__(router.Handler)
        h.wfile = io.BytesIO()
        h._sse_started = True
        h._sse_door = "anthropic"
        h.close_connection = False
        h.send_response = MagicMock()
        h._error(502, "anthropic", "upstream dropped")
        raw = h.wfile.getvalue().decode("utf-8")
        h.send_response.assert_not_called()
        self.assertIn("event: error\n", raw)
        self.assertIn('"type": "error"', raw)
        self.assertIn("upstream dropped", raw)
        self.assertNotIn("data: [DONE]", raw)
        self.assertTrue(raw.endswith("0\r\n\r\n"))

        # 2. Real _watch_client disconnect watcher aborts an in-flight upstream wait via loopback sockets
        srv_sock = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]
        cli = _sock.create_connection(("127.0.0.1", port))
        peer, _ = srv_sock.accept()
        srv_sock.close()

        closed_evt = threading.Event()
        fake_conn = MagicMock()

        def _slow_getresp():
            closed_evt.wait(timeout=3.0)
            raise OSError("upstream closed by watcher")

        fake_conn.getresponse.side_effect = _slow_getresp
        h2 = router.Handler.__new__(router.Handler)
        h2.connection = peer
        h2.wfile = io.BytesIO()
        h2._sse_started = False
        h2._sse_door = "openai"
        try:
            def _close_cli():
                time.sleep(0.1)
                cli.close()

            threading.Thread(target=_close_cli, daemon=True).start()
            with patch.object(router.http.client, "HTTPConnection", return_value=fake_conn), \
                 patch.object(router.northcua_harness, "_close_http_conn", side_effect=lambda _c: closed_evt.set()):
                with self.assertRaises(ConnectionAbortedError):
                    h2._open_upstream("/v1/chat/completions", b"{}", {}, "m", "openai", {})
            self.assertTrue(closed_evt.is_set())
        finally:
            for s in (cli, peer):
                try:
                    s.close()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
