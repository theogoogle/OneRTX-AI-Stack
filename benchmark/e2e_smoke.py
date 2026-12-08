"""Tier-3 live end-to-end smoke suite for the local AI stack.

Grouped by cost & side effects (excluded from offline `test_*.py` unittest discovery):
  --fast-live  Default when no flag is given (0 GPU swaps, 0 Tavily credits, ~5-10 s)
  --gpu        Live GPU inference, tool bridges, HTML repair, Auto->OpenCode & ComfyUI
  --net        External internet single-fetch checks (Met Office, YouTube, Yahoo Finance)
  --tavily     Opt-in Deep Research run (spends real Tavily credits + uses GPU)
  --all        Run all groups above

Rule #6 safety guard: `--gpu` and `--tavily` abort cleanly (exit 2) if `:4000/health`
reports `llm_inflight != 0`, `image_busy`, `voice_busy`, or `transitioning`.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import http.client
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

HOME = Path.home()
AI_DIR = HOME / "AI"
SCRIPTS_DIR = HOME / ".lmstudio" / "scripts"
OPEN_WEBUI_DIR = AI_DIR / "open-webui"
PROJECTS_DIR = AI_DIR / "projects"
FT_DIR = AI_DIR / "family-table"
ROUTER_URL, WEBUI_URL, MCP_URL = "http://127.0.0.1:4000", "http://127.0.0.1:8282", "http://127.0.0.1:8933/mcp"
NO_WINDOW = 0x08000000

for _p in (str(Path(__file__).resolve().parent), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _raw_http(port: int, method: str, path: str, headers: dict | None = None, body: bytes | None = None, timeout: int = 10) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.putrequest(method, path, skip_host=any(k.lower() == "host" for k in hdrs))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if body is not None and not any(k.lower() == "content-length" for k in hdrs):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _http_json(method: str, url: str, payload=None, headers: dict | None = None, timeout: int = 30) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = dict(headers or {})
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} on {method} {url}: {e.read().decode('utf-8', 'ignore')[:300]}") from None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mint_admin_jwt() -> str:
    secret = (OPEN_WEBUI_DIR / ".webui_secret_key").read_text(encoding="utf-8-sig").strip().encode("utf-8")
    with contextlib.closing(sqlite3.connect(str(OPEN_WEBUI_DIR / "data" / "webui.db"))) as db:
        row = db.execute("SELECT u.id, a.session_stamp FROM user u JOIN auth a ON a.id=u.id WHERE u.role='admin' LIMIT 1").fetchone()
    assert row, "No admin user found in webui.db"
    now = int(time.time())
    hdr = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = {"id": row[0], "session_stamp": row[1], "mfa_verified": True, "jti": str(uuid.uuid4()), "iat": now, "exp": now + 900}
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    sig = _b64url(hmac.new(secret, f"{hdr}.{body}".encode("ascii"), hashlib.sha256).digest())
    return f"{hdr}.{body}.{sig}"


def _webui_req(path: str, token: str, method: str = "GET", payload=None, timeout: int = 30) -> dict:
    return _http_json(method, f"{WEBUI_URL}{path}", payload=payload, headers={"Authorization": f"Bearer {token}", "Origin": WEBUI_URL}, timeout=timeout)


def _guard_gpu_idle() -> dict:
    try:
        h = _http_json("GET", f"{ROUTER_URL}/health", timeout=5)
    except Exception as exc:
        print(f"ABORT (Rule #6): cannot reach {ROUTER_URL}/health ({exc})", file=sys.stderr)
        raise SystemExit(2) from None
    gpu = h.get("gpu") or {}
    if gpu.get("llm_inflight", 0) != 0 or gpu.get("image_busy") or gpu.get("voice_busy") or gpu.get("transitioning"):
        print(f"ABORT (Rule #6 GPU busy): {gpu}", file=sys.stderr)
        raise SystemExit(2)
    return h


# ------------------------------------------------------------------ --fast-live
def check_router_health_and_models() -> None:
    h = _http_json("GET", f"{ROUTER_URL}/health", timeout=5)
    assert h.get("status") == "ok" and isinstance(h.get("cpu_inflight"), int), h
    assert (h.get("gpu") or {}).get("transitioning") is False and isinstance(h.get("loaded"), list), h
    m = _http_json("GET", f"{ROUTER_URL}/v1/models", timeout=5)
    ids = {item.get("id") for item in (m.get("data") or [])}
    assert m.get("object") == "list" and {"auto", "fast", "think", "deep", "voice"} <= ids, ids
    print(f"PASS  [fast-live] router /health & /v1/models (cpu_inflight={h['cpu_inflight']}, loaded={len(h['loaded'])})")


def check_local_guard_live() -> None:
    for port, method, path, hdrs, expect in (
        (4000, "GET", "/health", {"Sec-Fetch-Site": "cross-site"}, 403),
        (4000, "GET", "/health", {"Origin": "https://evil.example"}, 403),
        (4000, "GET", "/health", {"Host": "evil.example:4000"}, 403),
        (4001, "HEAD", "/_e2e_probe_missing.html", {"Sec-Fetch-Site": "cross-site"}, 404),
        (4001, "HEAD", "/_e2e_probe_missing.html", {"Origin": "https://evil.example"}, 403),
        (8945, "GET", "/", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}, 200),
        (8945, "GET", "/health", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"}, 403),
    ):
        st, _ = _raw_http(port, method, path, hdrs)
        assert st == expect, f":{port} {method} {path} ({hdrs}) expected {expect}, got {st}"
    print("PASS  [fast-live] local_guard (:4000 403, :4001 HEAD 404, :8945 nav 200 / no-cors 403)")


def check_northcua_mcp() -> None:
    init = _http_json("POST", MCP_URL, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e-smoke", "version": "1.0"}},
    }, timeout=5)
    res = init.get("result") or {}
    assert (res.get("serverInfo") or {}).get("name") == "northcua-harness" and "tools" in (res.get("capabilities") or {}), init
    listed = _http_json("POST", MCP_URL, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, timeout=5)
    tools = [t.get("name") for t in ((listed.get("result") or {}).get("tools") or [])]
    assert "desktop_use" in tools, f"desktop_use missing from :8933/mcp: {tools}"
    print(f"PASS  [fast-live] :8933/mcp initialize + tools/list ({tools})")


def check_desktop_hud_stop() -> None:
    import northcua_harness

    proc = subprocess.Popen(
        [northcua_harness._python_console_exe(), "-I", str(northcua_harness.HUD_SCRIPT), "--mode", "hud", "--task", "Smoke STOP"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", creationflags=NO_WINDOW,
    )
    try:
        time.sleep(0.35)
        assert proc.poll() is None and proc.stdin is not None, "HUD exited before STOP"
        proc.stdin.write(json.dumps({"action": "stop"}) + "\n")
        proc.stdin.flush()
        rc = proc.wait(timeout=5)
        out = (proc.stdout.read() if proc.stdout else "").strip()
        assert rc == 42 and "STOP" in out, f"Expected exit 42 + 'STOP', got rc={rc} out={out!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s:
                s.close()
    print("PASS  [fast-live] desktop_hud.py --mode hud STOP action -> exit 42")


def check_openwebui_dropdown_and_db_privacy() -> None:
    tok = _mint_admin_jwt()
    models = _webui_req("/api/models", tok).get("data") or []
    ids = [m.get("id", "") for m in models]
    oc_idx = next((i for i, m in enumerate(models) if "Open Code" in (m.get("name") or "")), None)
    cc_idx = next((i for i, m in enumerate(models) if "Claude Code" in (m.get("name") or "")), None)
    think_idx = next((i for i, mid in enumerate(ids) if mid == "think"), None)
    deep_idx = next((i for i, mid in enumerate(ids) if mid == "deep"), None)
    assert oc_idx is not None and cc_idx is not None, f"1-click agents missing: {[m.get('name') for m in models]}"
    if think_idx is not None:
        assert oc_idx == think_idx + 1 and cc_idx == think_idx + 2, (think_idx, oc_idx, cc_idx)
    for label, idx in (("Open Code", oc_idx), ("Claude Code", cc_idx), ("think", think_idx), ("deep", deep_idx)):
        if idx is not None:
            desc = ((models[idx].get("info") or {}).get("meta") or {}).get("description") or ""
            assert "Qwen 4" in desc, f"Expected 'Qwen 4' in {label} description: {desc!r}"
    for m in models:
        meta = (m.get("info") or {}).get("meta") or {}
        if meta.get("hidden"):
            continue
        hay = f"{m.get('name', '')} {meta.get('description', '')}".lower()
        for retired in ("qwen 3.8", "qwen3.8", "qwen 3.6", "qwen3.6"):
            assert retired not in hay, f"Retired label {retired!r} in visible model {m.get('id')!r}: {hay!r}"

    with contextlib.closing(sqlite3.connect(str(OPEN_WEBUI_DIR / "data" / "webui.db"))) as con:
        pub = con.execute("SELECT resource_id FROM access_grant WHERE resource_type='tool' AND principal_id='*'").fetchall()
        assert pub == [], f"Unexpected public tool grants: {pub}"
        active = {r[0] for r in con.execute("SELECT id FROM tool WHERE is_active=1")}
        req_tools = {
            "generate_slides", "advanced_deck", "family_table", "google_workspace",
            "youtube_transcript", "export_document", "deep_research", "smart_visuals", "market_finance",
        }
        assert req_tools <= active, f"Missing active private tools: {req_tools - active}"
        fns = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT id, type, is_active, is_global FROM function")}
        assert fns.get("export_message_action") == ("action", 1, 1) and fns.get("adaptive_memory") == ("filter", 1, 1), fns
    print("PASS  [fast-live] Open WebUI /api/models 1-click agents & Qwen 4 labels + webui.db 0 public grants")


def check_playwright_html_render() -> None:
    import html_files

    sample_html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Smoke Canvas</title>"
        "<style>html,body,canvas{margin:0;width:100vw;height:100vh;display:block;overflow:hidden}"
        "#ov{position:fixed;inset:0;background:#111;color:#fff;display:flex;align-items:center;justify-content:center}</style>"
        "</head><body><canvas id='c' width='640' height='400'></canvas>"
        "<div id='ov'><button id='go'>Start</button></div><script>"
        "const ctx=document.getElementById('c').getContext('2d');ctx.fillStyle='#2a7';ctx.fillRect(0,0,640,400);"
        "document.getElementById('go').addEventListener('click',()=>{document.getElementById('ov').style.display='none';});"
        "</script></body></html>"
    )
    with tempfile.TemporaryDirectory(prefix="e2e_pw_") as td:
        p = Path(td) / "smoke.html"
        p.write_text(sample_html, encoding="utf-8")
        res = html_files.check(p)
        assert res and not res.get("failed") and not res.get("errors") and not res.get("covered"), res
        assert res.get("canvas") is True and res.get("clicked") == "Start", res
    print("PASS  [fast-live] Playwright html_check.js single render (0 errors, Start clicked, canvas visible)")


# ------------------------------------------------------------------ --gpu
def _stream_openai_sse(payload: dict, timeout: int = 180) -> dict:
    req = urllib.request.Request(
        f"{ROUTER_URL}/v1/chat/completions", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    out = {"selected_model_id": None, "content": "", "reasoning_chars": 0, "fn_name": "", "fn_args": "", "finish_reason": None}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", "ignore").strip()
            if not line.startswith("data: "):
                continue
            d = line[6:].strip()
            if d == "[DONE]":
                break
            evt = json.loads(d)
            if evt.get("selected_model_id"):
                out["selected_model_id"] = evt["selected_model_id"]
            ch = (evt.get("choices") or [{}])[0]
            delta = ch.get("delta") or {}
            out["content"] += delta.get("content") or ""
            out["reasoning_chars"] += len(delta.get("reasoning_content") or "")
            for tc in delta.get("tool_calls") or []:
                fn = tc.get("function") or {}
                out["fn_name"] += fn.get("name") or ""
                out["fn_args"] += fn.get("arguments") or ""
            if ch.get("finish_reason"):
                out["finish_reason"] = ch["finish_reason"]
    return out


def check_gpu_anthropic_and_tool_bridge() -> None:
    anth_tools = [{"name": "get_probe_code", "description": "Return probe code for a key.",
                   "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}]
    msg1 = {"role": "user", "content": "Call get_probe_code with key='alpha'. Call the tool immediately without prose."}
    hdrs = {"anthropic-version": "2023-06-01"}
    r1 = _http_json("POST", f"{ROUTER_URL}/v1/messages",
                    {"model": "local-think", "max_tokens": 12288, "stream": False, "tools": anth_tools, "messages": [msg1]}, hdrs, 180)
    assert r1.get("stop_reason") == "tool_use", r1
    tu = next((b for b in (r1.get("content") or []) if b.get("type") == "tool_use"), None)
    assert tu and tu.get("name") == "get_probe_code" and (tu.get("input") or {}).get("key") == "alpha", tu
    asst_blocks = [b for b in (r1.get("content") or []) if b.get("type") in ("text", "tool_use")]
    r2 = _http_json("POST", f"{ROUTER_URL}/v1/messages", {
        "model": "local-think", "max_tokens": 12288, "stream": False, "tools": anth_tools,
        "messages": [msg1, {"role": "assistant", "content": asst_blocks},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tu["id"], "content": "PROBE-7419"}]}],
    }, hdrs, 180)
    final_txt = "".join(b.get("text", "") for b in (r2.get("content") or []) if b.get("type") == "text")
    assert "PROBE-7419" in final_txt, final_txt

    bridge = _stream_openai_sse({
        "model": "pro", "stream": True,
        "messages": [{"role": "user", "content": "Call write_probe with path='probe.txt' and text='ok'. Call the tool immediately."}],
        "tools": [{"type": "function", "function": {
            "name": "write_probe", "description": "Write probe text to a path",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "text": {"type": "string"}}, "required": ["path", "text"]},
        }}],
    })
    assert bridge["fn_name"] == "write_probe" and json.loads(bridge["fn_args"]) == {"path": "probe.txt", "text": "ok"}, bridge
    assert bridge["finish_reason"] == "tool_calls", bridge
    recent = (_http_json("GET", f"{ROUTER_URL}/health", timeout=5).get("recent_decisions") or [{}])[0]
    assert recent.get("translated") == "openai->anthropic for thinking cap + tools", recent
    print(f"PASS  [gpu] /v1/messages tool round-trip + OpenAI->Anthropic bridge (reasoning={bridge['reasoning_chars']} chars)")


def check_gpu_warm_stay_qwen4() -> None:
    import router

    loaded = _http_json("GET", f"{ROUTER_URL}/health", timeout=5).get("loaded") or []
    if not any(router.MODELS["deep"] in m for m in loaded) or any(router.MODELS["fast"] in m for m in loaded):
        _http_json("POST", f"{ROUTER_URL}/v1/chat/completions",
                   {"model": "code", "stream": False, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply OK."}]}, timeout=180)
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
             for n in ("get_current_timestamp", "calculate_timestamp", "generate_image", "edit_image")]
    res = _stream_openai_sse({"model": "auto", "stream": True, "tools": tools,
                              "messages": [{"role": "user", "content": "What is the capital of Portugal? Reply in one short sentence."}]})
    assert res["selected_model_id"] == "warm-qwen4" and "lisbon" in res["content"].lower() and not res["fn_name"], res
    recent = (_http_json("GET", f"{ROUTER_URL}/health", timeout=5).get("recent_decisions") or [{}])[0]
    assert recent.get("swap") is False and recent.get("model") == router.MODELS["deep"] and recent.get("thinking") is False, recent
    print("PASS  [gpu] Qwen 4 warm-stay with generate_image/edit_image tools (swap=False, selected_model_id='warm-qwen4')")


def check_gpu_html_auto_repair() -> None:
    import html_files
    import router

    broken_html = (
        "<!DOCTYPE html>\n<html><head><meta charset='utf-8'><title>Repair Probe</title></head>\n"
        "<body><h1 id='out'>0</h1><button id='btn'>Add</button>\n<script>\n"
        "const stepSize = 1;\nlet total = 0;\nconst stepSize = 2;\n"
        "document.getElementById('btn').addEventListener('click', () => {\n"
        "  total += stepSize; document.getElementById('out').textContent = String(total);\n});\n</script></body></html>"
    )
    info: dict = {}
    saved_path = None
    try:
        footer = router.Handler._html_footer_with_repair(
            {"messages": [{"role": "user", "content": "Build a simple HTML click counter."}]},
            f"```html\n{broken_html}\n```", router.MODELS["deep"], info,
        )
        saved_path = Path(info["html_file"]) if info.get("html_file") else None
        assert saved_path and saved_path.exists() and info.get("html_check") == "ok", info
        assert info.get("html_repaired") or info.get("html_auto_repaired") or "repaired" in (footer or "").lower(), (info, footer)
        recheck = html_files.check(saved_path)
        assert recheck and not recheck.get("errors") and not recheck.get("covered") and not recheck.get("failed"), recheck
        st, _ = _raw_http(4001, "GET", f"/{saved_path.relative_to(AI_DIR / 'generated').as_posix()}")
        assert st == 200, st
        print(f"PASS  [gpu] 1-turn HTML auto-repair on {router.MODELS['deep']} ({saved_path.name})")
    finally:
        if saved_path and saved_path.exists():
            saved_path.unlink(missing_ok=True)


def _poll_chat_message_done(token: str, chat_id: str, msg_id: str, timeout_s: int = 360) -> dict:
    deadline = time.time() + timeout_s
    last_msg: dict = {}
    while time.time() < deadline:
        msgs = (((_webui_req(f"/api/v1/chats/{chat_id}", token).get("chat") or {}).get("history") or {}).get("messages") or {})
        last_msg = msgs.get(msg_id) or {}
        if last_msg.get("done") is True:
            return last_msg
        time.sleep(2.0)
    raise TimeoutError(f"Timed out waiting for message {msg_id} in chat {chat_id}; last={last_msg}")


def _cleanup_webui(token: str, chat_id: str | None = None, file_ids: tuple[str, ...] | list[str] = ()) -> None:
    if chat_id:
        try:
            _webui_req(f"/api/v1/chats/{chat_id}", token, method="DELETE")
        except Exception:
            pass
    for fid in file_ids:
        try:
            _webui_req(f"/api/v1/files/{fid}", token, method="DELETE")
        except Exception:
            pass


def check_gpu_auto_opencode_and_followup(token: str) -> None:
    pkg_dir = PROJECTS_DIR / "_e2e_probe_pkg"
    shutil.rmtree(pkg_dir, ignore_errors=True)
    chat_id = None
    try:
        u1, a1 = str(uuid.uuid4()), str(uuid.uuid4())
        p1 = (
            "Create a multi-file Python package inside subfolder `_e2e_probe_pkg` with two files: "
            "`_e2e_probe_pkg/__init__.py` (exporting `add` and `multiply`) and `_e2e_probe_pkg/math_ops.py` "
            "(implementing `add(a, b)` and `multiply(a, b)`), plus `_e2e_probe_pkg/test_math_ops.py` with pytest unit tests. "
            "IMPORTANT: Use ONLY your file `write` tool — do NOT call `bash` or run shell commands — then reply `DONE`."
        )
        res1 = _webui_req("/api/chat/completions", token, "POST", {
            "model": "auto", "session_id": "e2e-smoke-opencode", "parent_id": None, "id": a1,
            "user_message": {"id": u1, "parentId": None, "role": "user", "content": p1},
            "messages": [{"role": "user", "content": p1}], "stream": True,
        }, timeout=60)
        chat_id = res1.get("chat_id")
        assert chat_id, res1
        m1 = _poll_chat_message_done(token, chat_id, a1)
        assert "Open Code" in (m1.get("modelName") or "") and str(m1.get("model") or "").startswith("agent:"), m1
        assert (m1.get("meta") or {}).get("agent") and (pkg_dir / "math_ops.py").exists() and (pkg_dir / "__init__.py").exists()

        u2, a2 = str(uuid.uuid4()), str(uuid.uuid4())
        p2 = "Also add `subtract(a, b)` to `_e2e_probe_pkg/math_ops.py` using your edit/write tool only (do NOT call bash), then reply DONE."
        _webui_req("/api/chat/completions", token, "POST", {
            "model": "auto", "chat_id": chat_id, "session_id": "e2e-smoke-opencode", "parent_id": a1, "id": a2,
            "user_message": {"id": u2, "parentId": a1, "role": "user", "content": p2},
            "messages": [{"role": "user", "content": p1}, {"role": "assistant", "content": m1.get("content") or "DONE"}, {"role": "user", "content": p2}],
            "stream": True,
        }, timeout=60)
        m2 = _poll_chat_message_done(token, chat_id, a2)
        assert "Open Code" in (m2.get("modelName") or ""), m2.get("modelName")
        ns: dict = {}
        exec((pkg_dir / "math_ops.py").read_text(encoding="utf-8"), ns)
        assert ns["add"](2, 3) == 5 and ns["multiply"](4, 5) == 20 and ns["subtract"](9, 4) == 5
        print("PASS  [gpu] Auto -> Open Code multi-file build + Turn-2 same-session resume")
    finally:
        _cleanup_webui(token, chat_id)
        shutil.rmtree(pkg_dir, ignore_errors=True)


def check_gpu_plain_text_comfy_image(token: str) -> None:
    with contextlib.closing(sqlite3.connect(str(OPEN_WEBUI_DIR / "data" / "webui.db"))) as db:
        row = db.execute("SELECT value FROM config WHERE key='terminal_server.connections'").fetchone()
    conns = json.loads(row[0]) if row and row[0] else []
    tid = conns[0].get("id") if conns else None
    chat_id, file_ids = None, []
    try:
        u_id, a_id = str(uuid.uuid4()), str(uuid.uuid4())
        prompt = ("generate the picture of a cat in an anime style that is waiting in front of a japanese house, "
                  "the weather around is lovely and the surroundings are rice fields and mountains")
        payload = {
            "model": "auto", "session_id": "e2e-smoke-image", "parent_id": None, "id": a_id, "features": {},
            "user_message": {"id": u_id, "parentId": None, "role": "user", "content": prompt},
            "messages": [{"role": "user", "content": prompt}], "stream": True,
            **({"terminal_id": tid} if tid else {}),
        }
        chat_id = _webui_req("/api/chat/completions", token, "POST", payload, timeout=60).get("chat_id")
        assert chat_id
        msg = _poll_chat_message_done(token, chat_id, a_id)
        low = (msg.get("content") or "").lower()
        assert "cannot directly generate" not in low and "i cannot generate" not in low, msg.get("content")
        imgs = [f for f in (msg.get("files") or []) if isinstance(f, dict) and f.get("type") == "image"]
        assert imgs, msg.get("files")
        file_ids = [f["id"] for f in imgs if f.get("id")]
        img_url = imgs[0].get("url") or f"/api/v1/files/{imgs[0]['id']}/content"
        req = urllib.request.Request(f"{WEBUI_URL}{img_url}", headers={"Authorization": f"Bearer {token}", "Origin": WEBUI_URL})
        with urllib.request.urlopen(req, timeout=30) as resp:
            png = resp.read()
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 50_000, len(png)
        gpu = _http_json("GET", f"{ROUTER_URL}/health", timeout=5).get("gpu") or {}
        assert not gpu.get("image_busy") and not gpu.get("comfy_dirty"), gpu
        print(f"PASS  [gpu] Plain-text Auto ComfyUI Qwen-Image-2.1 PNG ({len(png) // 1024} KB) + VRAM cleanup")
    finally:
        _cleanup_webui(token, chat_id, file_ids)


# ------------------------------------------------------------------ --net & --tavily
def check_net_single_fetches() -> None:
    for d in (str(FT_DIR), str(AI_DIR / "market-finance")):
        if d not in sys.path:
            sys.path.insert(0, d)
    import finance_cli
    import pipeline as ft

    met = ft.fetch_metoffice("2026-12-07", FT_DIR / "config.example.json")
    assert met["file_date"] == "2026-12-07" and len(met["week_days"]) == 7 and all(d.get("at8") for d in met["week_days"]) and met["weather"]["high"] is not None

    spec = importlib.util.spec_from_file_location("owui_yt_smoke", str(OPEN_WEBUI_DIR / "tools" / "youtube_transcript.py"))
    assert spec and spec.loader
    yt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(yt)
    yt_data = yt._fetch_transcript_sync("dQw4w9WgXcQ", "en,fr")
    assert yt_data["video_id"] == "dQw4w9WgXcQ" and len(yt_data["paragraphs"]) >= 3 and yt_data["word_count"] > 50
    card = yt.render_transcript_html_card(yt_data)
    assert "iframe:height" in card and "yt-search" in card

    with tempfile.TemporaryDirectory(prefix="e2e_fin_") as td:
        q_png, q_html = Path(td) / "nvda.png", Path(td) / "nvda.html"
        q = finance_cli.cmd_quote("NVDA", "1mo", str(q_png), html_out=str(q_html))
        assert q["ok"] and q["price"] > 0 and q_png.stat().st_size > 15_000 and q_html.stat().st_size > 6_000, q
        html_txt = q_html.read_text(encoding="utf-8")
        assert all(f">{lbl}</button>" in html_txt and lbl in (q.get("range_returns") or {}) for lbl in ("24H", "7D", "1M", "1Y", "5Y"))
    print(f"PASS  [net] Single-fetch Met Office + YouTube ({yt_data['word_count']}w) + Yahoo Finance (NVDA={q['price']})")


def check_tavily_deep_research() -> None:
    dr_dir = str(AI_DIR / "deep-research")
    if dr_dir not in sys.path:
        sys.path.insert(0, dr_dir)
    import engine as dr_engine

    with tempfile.TemporaryDirectory(prefix="e2e_dr_") as td:
        res = dr_engine.run_research("NASA Voyager 1 one light-day milestone November 2026", language="en", out_dir=Path(td), export_pdf_flag=True)
        pdf_p = Path(res["pdf_path"]) if res.get("pdf_path") else None
        assert res.get("ok") and res.get("sources_count", 0) >= 3 and "## " in res["report_markdown"] and "[1]" in res["report_markdown"], res
        assert pdf_p and pdf_p.is_file() and pdf_p.stat().st_size > 15_000 and pdf_p.read_bytes()[:5] == b"%PDF-"
        print(f"PASS  [tavily] Deep Research ({res['sources_count']} sources, PDF={pdf_p.stat().st_size} B)")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Tier-3 live E2E smoke suite for the local AI stack.")
    ap.add_argument("--fast-live", action="store_true", help="Run fast live checks (0 GPU swaps, 0 Tavily credits; default).")
    ap.add_argument("--gpu", action="store_true", help="Run live GPU checks (aborts exit 2 if GPU busy).")
    ap.add_argument("--net", action="store_true", help="Run single-fetch external internet checks (0 Tavily credits).")
    ap.add_argument("--tavily", action="store_true", help="Opt-in Deep Research run (spends Tavily credits; aborts exit 2 if GPU busy).")
    ap.add_argument("--all", action="store_true", help="Run --fast-live, --gpu, --net, and --tavily.")
    args = ap.parse_args(argv)
    if args.all:
        args.fast_live = args.gpu = args.net = args.tavily = True
    elif not (args.fast_live or args.gpu or args.net or args.tavily):
        args.fast_live = True

    t0 = time.monotonic()
    if args.gpu or args.tavily:
        _guard_gpu_idle()
    if args.fast_live:
        check_router_health_and_models()
        check_local_guard_live()
        check_northcua_mcp()
        check_desktop_hud_stop()
        check_openwebui_dropdown_and_db_privacy()
        check_playwright_html_render()
    if args.gpu:
        tok = _mint_admin_jwt()
        check_gpu_anthropic_and_tool_bridge()
        check_gpu_warm_stay_qwen4()
        check_gpu_html_auto_repair()
        check_gpu_auto_opencode_and_followup(tok)
        check_gpu_plain_text_comfy_image(tok)
    if args.net:
        check_net_single_fetches()
    if args.tavily:
        check_tavily_deep_research()
    print(f"\nALL SELECTED E2E SMOKE CHECKS PASSED in {time.monotonic() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
