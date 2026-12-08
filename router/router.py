"""
Local model router v3 -> LM Studio (127.0.0.1:1234). Listens on 127.0.0.1:4000.

Doors:
  POST /v1/messages           Anthropic format (Claude Code via claude-local)
  POST /v1/chat/completions   OpenAI format (Open WebUI, OpenCode, scripts, chat apps)
  POST /v1/embeddings         passed straight through
  POST /v1/images/generations & /v1/images/edits   ComfyUI (Qwen-Image-2.1) with GPU swap guard
  POST /v1/audio/speech       Podcast Voice Studio (127.0.0.1:8945) with GPU swap guard
  POST /route-check           CPU-only preflight for Open WebUI Smart -> OpenCode dispatch
  POST /v1/web/search         Tavily external web search for Open WebUI

Tiers (12 GB RTX GPU + 64 GB RAM):
  fast    Gemma 4 12B (UD-Q4_K_XL)    ~53 tok/s   thinking off (opt-in on vision/explicit), 192K ctx
  flash   Qwen3.5-4B (CPU, always on) ~25 tok/s   thinking off, instant fallback when GPU busy, 32K ctx
  code    Qwen4-35B-A3B (UD-Q4_K_XL)  ~37 tok/s   thinking off, 256K ctx (warm-stay & quick coding)
  think   Qwen4-35B-A3B (UD-Q4_K_XL)  ~37 tok/s   thinking on (16K chat / 8K coding agent), 256K ctx
  deep    Qwen4-35B-A3B (UD-Q4_K_XL)  ~37 tok/s   Pro: flagship reasoning, 3D/sim, custom tools (16K), 256K ctx
  3d      Qwen3.5-4B-3D-Coder         ~50 tok/s   thinking on (40K cap + stall watchdog)
  screen  NorthCUA-Nano 9B            ~73 tok/s   thinking on, Computer Use / Browser / Desktop (128K)
  voice   Qwen3-TTS 1.7B / Chatterbox             Podcast Voice Studio narration on :8945

Aliases: pro -> deep, qwen4 -> deep, podcast -> voice (also with a "local-" prefix).
Housekeeping (background / *haiku* / Open WebUI "### Task:") runs on LFM3 (CPU) without swapping GPU models.
Unified CPU routing (tools + route + web/weather/query) runs in 1 call on Qwen3.5-4B (CPU) and is cached 60 s.
Capped thinking on the OpenAI door translates cleanly to LM Studio's Anthropic endpoint and back.

Standard library only. Log: router.log next to this file. Status: GET http://127.0.0.1:4000/health
"""

import base64
import copy
import hashlib
import http
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)   # router runs with pythonw -I (no script dir on sys.path)

import comfy_images      # noqa: E402  image generation/editing through ComfyUI
import html_files        # noqa: E402  HTML app save, file server, headless check & auto-repair
import local_guard       # noqa: E402  Host/Origin/Sec-Fetch-Site guard, ExclusiveServer, socket_disconnected
import northcua_harness  # noqa: E402  NorthCUA web/desktop harness + Playwright MCP browser loop
import page_text         # noqa: E402  Playwright accessibility snapshot compression
import rich_ui           # noqa: E402  Open WebUI 0.13+ SSE status/source/embeds + PhotoStreamRewriter
import token_ledger      # noqa: E402  token-usage.csv accounting
import voice_tts         # noqa: E402  local voice cloning + podcast narration client (:8945)
import web_search        # noqa: E402  Tavily search + Open-Meteo weather

import router_gpu        # noqa: E402  GPU/VRAM swap guard & CPU model keeper
from router_prompts import *   # noqa: E402, F403  pure constants, tier specs, regexes, system prompts
from router_protocol import *  # noqa: E402, F403  pure stateless message/token/tool/translation/planning helpers
from router_gpu import (  # noqa: E402
    COMFY_HOLD_MB,
    GpuBusyTimeout,
    IMAGE_WAIT_S,
    KEEPER_EVERY_S,
    SIDECAR_PROBE_TTL_S,
    SWAP_WAIT_S,
    _cpu_inflight,
    _cpu_manual_verified,
    _cpu_model_inflight,
    _drain_sidecars_for_llm,
    _gpu,
    _gpu_state,
    _http_loaded_model_ids,
    _keeper_loop,
    _model_inflight,
    _sidecar_probe_cache,
    cpu_slot,
    ensure_cpu_models,
    gpu_busy_with,
    gpu_llm_slot,
    image_slot,
    voice_slot,
)

# ---------------------------------------------------------------- runtime settings & compat re-exports
LISTEN_HOST, LISTEN_PORT = "127.0.0.1", int(os.environ.get("ROUTER_PORT", "4000"))
LMSTUDIO_HOST, LMSTUDIO_PORT = "127.0.0.1", int(os.environ.get("LMSTUDIO_PORT", "1234"))
LOG_FILE = Path(__file__).with_name("router.log")
LOG_MAX_BYTES = 2_000_000
SAVE_LAST_REQUEST = os.environ.get("ROUTER_DEBUG_SAVE_REQUESTS", "0") == "1"
OWUI_DB_PATH = Path.home() / "AI" / "open-webui" / "data" / "webui.db"
HEALTH_AVAIL_TTL_S = 5.0

# Stage 5.1 domain constant re-exports (backward compatibility for tests & evals)
ExclusiveServer = local_guard.ExclusiveServer
IMAGE_QUALITY_STEPS = comfy_images.IMAGE_QUALITY_STEPS
IMAGE_GEN_TOOLS = comfy_images.IMAGE_GEN_TOOLS
IMAGE_MODE_HINT = comfy_images.IMAGE_MODE_HINT
IMAGE_EDIT_DIRECT_RE = comfy_images.IMAGE_EDIT_DIRECT_RE
IMAGE_EDIT_FOLLOWUP_RE = comfy_images.IMAGE_EDIT_FOLLOWUP_RE
PURE_IMAGE_QUESTION_RE = comfy_images.PURE_IMAGE_QUESTION_RE
IMAGE_GEN_REQUEST_RE = comfy_images.IMAGE_GEN_REQUEST_RE
IMAGE_GEN_CODE_EXCLUDE_RE = comfy_images.IMAGE_GEN_CODE_EXCLUDE_RE
_ATTACHED_FILES_RE = comfy_images._ATTACHED_FILES_RE
VOICE_CHAT_RE = voice_tts.VOICE_CHAT_RE
VOICE_EXCLUDE_RE = voice_tts.VOICE_EXCLUDE_RE

# ---------------------------------------------------------------- mutable runtime state
_lock = threading.Lock()
_log_lock = threading.Lock()
_conversation_tier = OrderedDict()
_recent = deque(maxlen=50)
_started = time.time()
_model_state = {"at": 0.0, "models": {}}
_health_avail_cache = {"at": 0.0, "comfy": False, "voice": False}
_web_cache = OrderedDict()          # key -> (time, system text or None, info)
_unified_route_cache = OrderedDict()  # (cat_hash, rec_tup, prev_hash, snip) -> (ts, result_dict)
UNIFIED_FAIL_COOLDOWN_S = 15.0
_unified_unhealthy = [0.0, ""]        # [monotonic_until, err_name] — avoids 3x 15s stalls per failing turn
_last_owui_custom_tools = ()
_owui_db_tools_cache = OrderedDict()  # cache_key -> (ts, catalog_tuple)
_ORIG_HARNESS_DISCONNECTED = northcua_harness.socket_disconnected

class _ModuleGlobalsProxy:
    """Fallback namespace view when router.py is loaded via exec_module without sys.modules registration."""

    def __init__(self, ns):
        object.__setattr__(self, "_ns", ns)

    def __getattr__(self, name):
        ns = object.__getattribute__(self, "_ns")
        if name in ns:
            return ns[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        object.__getattribute__(self, "_ns")[name] = value


router_gpu.configure(sys.modules.get(__name__) or _ModuleGlobalsProxy(globals()))


def _invalidate_model_state():
    with _lock:
        _model_state["at"] = 0.0


def _cached_sidecar_available():
    now = time.time()
    with _lock:
        if now - _health_avail_cache["at"] < HEALTH_AVAIL_TTL_S:
            return _health_avail_cache["comfy"], _health_avail_cache["voice"]
    comfy_ok = comfy_images.available()
    voice_ok = voice_tts.available()
    with _lock:
        _health_avail_cache.update(at=time.time(), comfy=comfy_ok, voice=voice_ok)
    return comfy_ok, voice_ok


def _socket_disconnected(sock):
    """Delegate to local_guard.socket_disconnected while honoring monkeypatches on northcua_harness."""
    fn = northcua_harness.socket_disconnected
    if fn is _ORIG_HARNESS_DISCONNECTED:
        return local_guard.socket_disconnected(sock)
    return fn(sock)


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n"
    with _log_lock:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
                LOG_FILE.replace(LOG_FILE.with_suffix(".log.old"))
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


# ---------------------------------------------------------------- LM Studio helpers
def lmstudio_models():
    with _lock:
        if time.time() - _model_state["at"] < MODEL_STATE_TTL_S:
            return dict(_model_state["models"])
    models = {}
    conn = http.client.HTTPConnection(LMSTUDIO_HOST, LMSTUDIO_PORT, timeout=5)
    try:
        conn.request("GET", "/api/v0/models")
        for m in json.loads(conn.getresponse().read()).get("data", []):
            models[m["id"]] = m.get("state", "not-loaded")
    except Exception as e:
        log(f"could not read LM Studio model list: {e}")
    finally:
        conn.close()
    with _lock:
        _model_state.update(at=time.time(), models=models)
    return models


def count_internal(data, model, what):
    """Record the router's own internal LM Studio calls in the token ledger."""
    usage = data.get("usage") if isinstance(data, dict) else None
    i, o = token_ledger.usage_counts(usage)
    token_ledger.record("router internal", "router", what, model, i, o)


def _lmstudio_chat_call(model, req_body, what, timeout=CLASSIFY_TIMEOUT_S, parse_json=True, use_cpu_slot=False):
    """One non-streaming internal /v1/chat/completions call reading LMSTUDIO_HOST/PORT dynamically."""
    payload = json.dumps({"model": model, **req_body})
    conn = http.client.HTTPConnection(LMSTUDIO_HOST, LMSTUDIO_PORT, timeout=timeout)
    try:
        if use_cpu_slot:
            with cpu_slot(model):
                conn.request("POST", "/v1/chat/completions", payload, {"Content-Type": "application/json"})
                resp = conn.getresponse()
                data = json.loads(resp.read())
        else:
            conn.request("POST", "/v1/chat/completions", payload, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read())
        count_internal(data, model, what)
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}: {str(data)[:200]}")
        content = data["choices"][0]["message"].get("content") or ""
        return json.loads(content) if parse_json else content
    finally:
        conn.close()


# ---------------------------------------------------------------- Stage 5.1 domain delegates
def shrink_tool_pages(body):
    return page_text.shrink_messages(
        body.get("messages"),
        max_chars=PAGE_LIMIT_LAST,
        keep_recent=1,
        older_chars=PAGE_LIMIT_OLDER,
    )


def is_image_gen_request(text):
    return comfy_images.is_image_gen_request(text, screen_words_re=SCREEN_WORDS, max_chars=CLASSIFY_MAX_CHARS)


def _image_kwargs(body):
    return comfy_images.image_kwargs(body, quality_steps=IMAGE_QUALITY_STEPS)


def _parse_images_edit_request(content_type, raw_bytes):
    return comfy_images.parse_images_edit_request(content_type, raw_bytes)


def _chat_image_file_urls(messages):
    return comfy_images.chat_image_file_urls(messages, user_text_fn=user_text)


def has_prior_or_attached_image(messages):
    return comfy_images.has_prior_or_attached_image(messages, user_text_fn=user_text, has_image_fn=has_image)


def has_image_gen_intent(body):
    return comfy_images.has_image_gen_intent(
        body,
        screen_words_re=SCREEN_WORDS,
        max_chars=CLASSIFY_MAX_CHARS,
        user_text_fn=user_text,
        has_image_fn=has_image,
    )


def is_voice_chat_request(body, door="openai"):
    return voice_tts.is_voice_chat_request(
        body, door, user_text_fn=user_text, is_coding_agent_fn=is_coding_agent_tools
    )


def add_code_excerpts(body):
    return html_files.add_code_excerpts(body, user_text_fn=user_text)


# ---------------------------------------------------------------- custom tools & unified CPU router
def discover_custom_tools(body):
    """Extract custom Open WebUI / external user tools [(name, short_desc), ...] dynamically from body['tools']."""
    global _last_owui_custom_tools
    by_name = {}
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = (fn.get("name") or "").strip()
        if name and not _is_gui_or_agent_tool(name):
            by_name[name] = _extract_tool_desc(name, fn.get("description"))
    catalog = tuple(sorted(by_name.items()))
    if OPENWEBUI_BUILTIN_MARK <= tool_names(body):
        with _lock:
            _last_owui_custom_tools = catalog
    return catalog


def is_coding_agent_tools(body):
    """True for coding-agent callers (OpenCode / Claude Code / shell + file tools), False for Open WebUI & custom tools."""
    names = tool_names(body)
    if not names or OPENWEBUI_BUILTIN_MARK <= names:
        return False
    if {n.lower() for n in names} & AGENT_ONLY_TOOL_NAMES:
        return True
    if names & (ADVANCED_DECK_TOOLS | FAMILY_TABLE_TOOLS | AUTO_POWER_TOOL_NAMES | SLIDES_TOOLS):
        return False
    return not bool(discover_custom_tools(body))


def _get_fallback_owui_custom_tools(tool_ids=None):
    """Load active custom tools from webui.db (matching tool_ids when provided, else default 'auto' tools)."""
    cache_key = None if tool_ids is None else tuple(sorted({str(t) for t in tool_ids if isinstance(t, str) and t}))
    if cache_key == ():
        return ()
    now = time.time()
    with _lock:
        hit = _owui_db_tools_cache.get(cache_key)
        if hit and now - hit[0] < 30.0:
            _owui_db_tools_cache.move_to_end(cache_key)
            return hit[1]
    if not OWUI_DB_PATH.is_file():
        return ()
    try:
        import sqlite3
        con = sqlite3.connect(str(OWUI_DB_PATH), timeout=1.0)
        try:
            if cache_key is None:
                row = con.execute("SELECT meta FROM model WHERE id='auto'").fetchone()
                attached = set((json.loads(row[0] or "{}").get("toolIds") or [])) if row else set()
            else:
                attached = set(cache_key)
            by_name = {}
            for tid, specs_s in con.execute("SELECT id, specs FROM tool WHERE is_active=1"):
                if (cache_key is not None and tid not in attached) or (cache_key is None and attached and tid not in attached):
                    continue
                for s in json.loads(specs_s or "[]"):
                    n = (s.get("name") or "").strip()
                    if n and not _is_gui_or_agent_tool(n):
                        by_name[n] = _extract_tool_desc(n, s.get("description"))
        finally:
            con.close()
        catalog = tuple(sorted(by_name.items()))
    except Exception:
        catalog = ()
    with _lock:
        _owui_db_tools_cache[cache_key] = (now, catalog)
        _owui_db_tools_cache.move_to_end(cache_key)
        while len(_owui_db_tools_cache) > 32:
            _owui_db_tools_cache.popitem(last=False)
    return catalog


def _resolve_custom_tool_catalog(body, allow_fallback_catalog=False, extra_catalog=None, include_tools=True):
    if not include_tools or is_coding_agent_tools(body):
        return ()
    catalog = discover_custom_tools(body)
    if not catalog and extra_catalog:
        catalog = tuple(sorted(extra_catalog))
    if not catalog and allow_fallback_catalog:
        raw_tids = body.get("tool_ids") if isinstance(body, dict) else None
        catalog = _get_fallback_owui_custom_tools(tool_ids=raw_tids)
        if not catalog and raw_tids is None:
            with _lock:
                catalog = _last_owui_custom_tools
    return catalog


def classify_unified(body, allow_fallback_catalog=False, extra_catalog=None, include_tools=True):
    """Static-prefix 5-way unified CPU router on Qwen3.5-4B (tools + route + web/weather/query in 1 call).
    Cached 60s across /route-check -> decide() -> add_live_info() -> _route() -> _dispatch()."""
    default_empty = {
        "tools": (), "route": "fast", "tier": "fast", "shape": "chat", "domain": "",
        "web": False, "weather": False, "place": "", "query": "", "ms": 0, "source": "empty",
    }
    if not isinstance(body, dict):
        return dict(default_empty)
    catalog = _resolve_custom_tool_catalog(
        body, allow_fallback_catalog=allow_fallback_catalog,
        extra_catalog=extra_catalog, include_tools=include_tools,
    )
    avail_names = {n for n, _ in catalog}
    msgs = body.get("messages") or []
    last_u_idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].get("role") == "user"), None)
    if last_u_idx is None:
        return dict(default_empty)

    # 0 ms Fast path 1: mid-tool-loop after a custom tool already ran for this user turn
    if avail_names:
        mid_picked = [
            fn for m in msgs[last_u_idx + 1:] if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
            if (fn := ((tc.get("function") or {}).get("name") or tc.get("name") or "")) in avail_names
        ]
        if mid_picked:
            expanded = tuple(sorted(_expand_tool_siblings(mid_picked, avail_names)))
            return {**default_empty, "tools": expanded, "route": "deep", "tier": "deep", "source": "fastpath:mid_loop"}

    raw_u = user_text(msgs[last_u_idx].get("content"))
    if not raw_u:
        return dict(default_empty)
    txt = _ATTACHED_FILES_RE.sub("", raw_u).strip()
    snip = txt[:CLASSIFY_MAX_CHARS]

    # 0 ms Fast paths 2-4: literal YouTube URL, attached .pptx/.potx, explicit OpenCode request
    if (YOUTUBE_TOOLS & avail_names) and YOUTUBE_URL_RE.search(snip) and not _YOUTUBE_CODE_EXCLUDE_RE.search(snip):
        return {**default_empty, "tools": tuple(sorted(YOUTUBE_TOOLS & avail_names)), "route": "deep", "tier": "deep", "source": "fastpath:youtube"}
    if (SLIDES_TOOLS & avail_names) and _PPTX_REF_RE.search(raw_u) and not SLIDES_CODE_EXCLUDE_RE.search(snip):
        expanded = tuple(sorted(_expand_tool_siblings(SLIDES_TOOLS & avail_names, avail_names)))
        return {**default_empty, "tools": expanded, "route": "deep", "tier": "deep", "source": "fastpath:pptx"}
    if snip and EXPLICIT_OPENCODE_RE.search(snip):
        dom = "3d_sim" if (THREED_WORDS.search(snip) or SIM_3D_WORDS.search(snip)) else "logic_ui"
        return {**default_empty, "route": "code_opencode", "tier": "code", "shape": "opencode", "domain": dom, "source": "fastpath:opencode"}
    if not snip:
        return dict(default_empty)

    recent = []
    if avail_names:
        for m in msgs[:last_u_idx]:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    fn = (tc.get("function") or {}).get("name") or tc.get("name") or ""
                    if fn in avail_names and fn not in recent:
                        recent.append(fn)
    rec_tup = tuple(recent[-4:])

    cat_txt = "\n".join(f"- {n}: {d}" for n, d in catalog) if catalog else "(none)"
    cat_hash = hashlib.sha1(cat_txt.encode("utf-8", "ignore")).hexdigest()[:12]
    prior = _extract_prior_questions(msgs, last_u_idx, snip)
    prev_hash = hashlib.sha1(prior.encode("utf-8", "ignore")).hexdigest()[:12] if prior else ""
    ckey = (cat_hash, rec_tup, prev_hash, snip)
    with _lock:
        hit = _unified_route_cache.get(ckey)
        if hit and time.time() - hit[0] < ROUTE_CACHE_TTL_S:
            _unified_route_cache.move_to_end(ckey)
            src = hit[1].get("source", "")
            return {**hit[1], "source": src if str(src).startswith("unavailable:") else "cache"}
        if time.monotonic() < _unified_unhealthy[0]:
            return {**default_empty, "ms": 0, "source": f"unavailable:{_unified_unhealthy[1] or 'cooldown'}"}

    t_names = [n for n, _ in catalog]
    req_body = build_unified_route_request(t_names, cat_txt, rec_tup, prior, snip, time.strftime("%Y-%m-%d"))
    t0 = time.time()
    try:
        out = _lmstudio_chat_call(
            SEMANTIC_ROUTER_MODEL, req_body, "unified route",
            timeout=CLASSIFY_TIMEOUT_S, parse_json=True, use_cpu_slot=True,
        )
        ms = int((time.time() - t0) * 1000)
    except Exception as e:
        err_name = e.__class__.__name__
        fail_res = {**default_empty, "ms": int((time.time() - t0) * 1000), "source": f"unavailable:{err_name}"}
        with _lock:
            if isinstance(e, (TimeoutError, OSError, http.client.HTTPException)):
                _unified_unhealthy[0] = time.monotonic() + UNIFIED_FAIL_COOLDOWN_S
                _unified_unhealthy[1] = err_name
            else:
                _unified_route_cache[ckey] = (time.time() - ROUTE_CACHE_TTL_S + UNIFIED_FAIL_COOLDOWN_S, dict(fail_res))
                _unified_route_cache.move_to_end(ckey)
        return fail_res

    result = postprocess_unified_route(out, txt, snip, msgs, avail_names, t_names, prior, ms, write_query)
    with _lock:
        _unified_route_cache[ckey] = (time.time(), dict(result))
        _unified_route_cache.move_to_end(ckey)
        while len(_unified_route_cache) > 128:
            _unified_route_cache.popitem(last=False)
    return result


def select_custom_tools(body, allow_cached_catalog=False, extra_catalog=None):
    """Discover custom tools in body and match relevant tool(s) via classify_unified (cached 60s across stages)."""
    empty = {
        "tools": set(), "tier": "", "ran": False, "system": "",
        "budget": None, "label": "", "skip_web": True, "source": "empty",
    }
    catalog = _resolve_custom_tool_catalog(
        body, allow_fallback_catalog=allow_cached_catalog,
        extra_catalog=extra_catalog, include_tools=True,
    )
    if not catalog:
        return empty
    u = classify_unified(body, allow_fallback_catalog=allow_cached_catalog, extra_catalog=catalog)
    picked = set(u["tools"])
    ran = u["source"] in ("unified", "cache")
    if picked:
        sys_p, bud, lbl, sw = _brief_for_tools(picked)
        return {
            "tools": picked, "tier": "deep", "ran": ran, "system": sys_p,
            "budget": bud, "label": lbl, "skip_web": sw, "source": u["source"],
        }
    return {**empty, "tier": u["tier"] if ran else "", "ran": ran, "source": u["source"]}


# ---------------------------------------------------------------- live web search & weather
def write_query(model, text, prev, for_slides=False):
    """Generate one concise search query on the CPU model; returns None on any error."""
    msg = (f"Earlier questions: {prev}\n" if prev else "") + f"New message: {text[:1500]}"
    req = {
        "temperature": 0,
        "max_tokens": 40,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": QUERY_WRITER_SYSTEM.format(today=web_search.today_text())},
            {"role": "user", "content": msg},
        ],
    }
    try:
        raw = _lmstudio_chat_call(model, req, "search query", timeout=30, parse_json=False)
        q = (raw or "").strip().strip('"').splitlines()[0].strip()
        if for_slides and q:
            q = _clean_query_noise(q)
        return q if 3 <= len(q) <= 200 else None
    except Exception:
        return None


def add_live_info(body, door, tier, reason, model=None, models=None, on_status=None, rich_citations=False):
    """Web search / weather for messages needing live facts (reuses classify_unified cache; never hits GPU)."""
    names = tool_names(body)
    force = door == "openai" and "search_web" in names     # Open WebUI's Web Search switch is on
    if tier not in ("fast", "think", "deep", "flash") or "uses tools" in reason or is_internal_call(body):
        return None
    if door == "openai" and any(tset & names for _, tset, *_ in EXPLICIT_TOGGLE_TOOLS):
        return None   # tool runs its own live search/data pipeline internally
    if not force and (
        "image generation" in reason
        or (door == "openai" and (IMAGE_GEN_TOOLS & names) and has_image_gen_intent(body))
    ):
        return None
    if door == "anthropic" and tier != "fast":
        return None
    if door == "openai" and is_coding_agent_tools(body):
        return None
    messages = body.get("messages") or []
    idx = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if idx is None:
        return None
    text = user_text(messages[idx].get("content"))
    if not text or TRIVIAL.match(text) or RAG_TEMPLATE.match(text):
        return None
    if not force and has_image(messages[idx].get("content")) and not EXPLICIT_WEB_IN_IMAGE_RE.search(text):
        return None

    u = None
    sel_tools = set()
    for_slides = False
    if door == "openai" and discover_custom_tools(body):
        u = classify_unified(body)
        if u["tools"]:
            sel_tools = set(u["tools"])
            _, _, _, skip_web = _brief_for_tools(sel_tools)
            if skip_web:
                return None
            for_slides = bool(sel_tools & SLIDES_TOOLS)

    snip = text[:CLASSIFY_MAX_CHARS]
    web_compare = bool(
        _WEB_COMPARE_RE.search(snip)
        and not BUILD_REQUEST.search(snip)
        and not CODE_FENCE.search(text)
        and not has_code_history(messages)
    )
    if not force and not for_slides and not web_compare and (
        is_coding_request(tier, reason)
        or BUILD_REQUEST.search(snip)
        or SOFTWARE_WORDS.search(snip)
        or has_code_history(messages)
    ):
        return None

    key = (
        conversation_key(messages)
        + hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:12]
        + f"|f={int(bool(force))}|rc={int(bool(rich_citations))}|fs={int(for_slides)}"
    )
    with _lock:
        hit = _web_cache.get(key)
    if hit and time.time() - hit[0] < web_search.CACHE_S:
        block, info = hit[1], {**copy.deepcopy(hit[2]), "cached": True}
        ui_cached = info.get("_ui") or {}
        if on_status and ui_cached.get("status_done"):
            on_status(ui_cached["status_done"])
    else:
        prev = _extract_prior_questions(messages, idx, _ATTACHED_FILES_RE.sub("", text).strip()[:CLASSIFY_MAX_CHARS])
        t = time.time()
        try:
            err_reason = None
            if u is None:
                try:
                    u = classify_unified(body, include_tools=(door == "openai"))
                except Exception as exc:
                    err_reason = exc.__class__.__name__
                    u = None
            if u is not None and u["source"].startswith("unavailable:"):
                err_reason = u["source"].split(":", 1)[1].strip() or "unavailable"
                u = None
            d = (
                {
                    "web": bool(u["web"]),
                    "weather": bool(u["weather"]),
                    "place": str(u["place"] or ""),
                    "query": str(u["query"] or ""),
                }
                if u is not None
                else {"web": False, "weather": False, "place": "", "query": ""}
            )
            stripped = text.strip()
            if not d["web"] and (
                force
                or web_search.STRONG_RECENCY_RE.search(stripped)
                or (web_search.LIVE_WORDS.search(stripped) and web_search.QUESTION.search(stripped))
            ):
                d["web"], d["backstop"] = True, not force
            if d["web"] and not d["weather"] and web_search.WEATHER_WORDS.search(text):
                place = d.get("place") or web_search.extract_weather_place(text, prev)
                if place or "weather" in text.lower() or "forecast" in text.lower() or "météo" in text.lower():
                    d["weather"], d["place"] = True, place or ""
            if err_reason and not d["web"]:
                return {"web": f"decision failed: {err_reason}"}
            if d["web"] and not d["weather"]:
                if d["query"]:
                    d["query"] = _clean_query_noise(d["query"])
                if not d["query"]:
                    q_writer = (
                        FLASH_MODEL
                        if (not err_reason and (not models or is_loaded(models, FLASH_MODEL)))
                        else None
                    )
                    if q_writer:
                        if on_status:
                            on_status(rich_ui.status_event("🔍 Preparing search query…", done=False))
                        q = write_query(q_writer, text, prev, for_slides=for_slides)
                        if q:
                            d["query"], d["query_by"] = q, q_writer
                    if not d["query"]:
                        d["query"] = stripped[:300]
                else:
                    d["query_by"] = SEMANTIC_ROUTER_MODEL
        except Exception as e:
            return {"web": f"decision failed: {e.__class__.__name__}"}
        info = {"web": "no", "web_decision_ms": int((time.time() - t) * 1000)}
        block = None
        if d.get("web"):
            block, more = web_search.lookup(
                key, d, on_status=on_status, rich_citations=rich_citations,
                user_message=text, for_slides=for_slides,
            )
            info.update(more)
            if d.get("query_by"):
                info["query_by"] = d["query_by"]
            if d.get("backstop"):
                info["web"] += " (backstop)"
            if force:
                info["web"] += " (switch on)"
        with _lock:
            _web_cache[key] = (time.time(), block, copy.deepcopy(info))
            while len(_web_cache) > 200:
                _web_cache.popitem(last=False)
    if block:
        inject_system(body, door, block)
        if door == "openai" and OPENWEBUI_BUILTIN_MARK <= names and not force and not sel_tools:
            info["tools_dropped"] = len(body.pop("tools", []) or [])
            body.pop("tool_choice", None)
    return info


# ---------------------------------------------------------------- auto routing (route_check + decide)
def _post_tool_warm_fast(messages, tool_set):
    """True when an explicit toggle tool just returned in this turn and Gemma is already warm in VRAM."""
    last_u_idx = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if last_u_idx is None:
        return False
    ran = any(
        m.get("role") == "assistant" and any(
            ((tc.get("function") or {}).get("name") or tc.get("name") or "") in tool_set
            for tc in (m.get("tool_calls") or [])
        )
        for m in messages[last_u_idx + 1:]
    )
    if not ran:
        return False
    loaded_m = lmstudio_models()
    return is_loaded(loaded_m, MODELS["fast"]) and not is_loaded(loaded_m, MODELS["deep"])


def _cache_tier(key, tier):
    with _lock:
        _conversation_tier[key] = tier
        _conversation_tier.move_to_end(key)
        while len(_conversation_tier) > 500:
            _conversation_tier.popitem(last=False)


def _resolve_auto_route(body, door="openai", *, preflight=False):
    """Shared auto-routing resolver powering both POST /route-check (preflight=True) and decide() (preflight=False)."""
    messages = body.get("messages") or []
    names = tool_names(body)
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    content = last_user.get("content") if last_user else ""
    text = user_text(content)
    snippet = text[:CLASSIFY_MAX_CHARS]

    if preflight:
        if not last_user:
            return {"dispatch": "chat", "reason": "no user message"}
        features = body.get("features")
        if isinstance(features, dict) and features.get("image_generation"):
            return {"dispatch": "chat", "tier": "fast", "reason": "image generation feature enabled"}
        tool_ids = body.get("tool_ids")
        if isinstance(tool_ids, list):
            toggle_by_id = {tid: ttier for tid, _, ttier, *_ in EXPLICIT_TOGGLE_TOOLS}
            for tid in tool_ids:
                if not isinstance(tid, str):
                    continue
                if tid in toggle_by_id:
                    return {"dispatch": "chat", "tier": toggle_by_id[tid], "reason": f"{tid} tool enabled"}
                if tid.startswith("server:"):
                    return {"dispatch": "chat", "reason": f"MCP server tool enabled ({tid})"}
        if not text or TRIVIAL.match(text) or OPENWEBUI_TASK.match(text) or RAG_TEMPLATE.match(text):
            return {"dispatch": "chat", "reason": "trivial or housekeeping"}
        if has_image(content):
            return {"dispatch": "chat", "reason": "image input"}
        if EXPLICIT_OPENCODE_RE.search(snippet):
            return {"dispatch": "opencode", "shape": "opencode", "domain": "logic_ui", "reason": "explicit OpenCode request"}
        if has_image_gen_intent(body):
            return {"dispatch": "chat", "tier": "fast", "reason": "image generation"}
        for _tid, tset, ttier, label, _fn, _sys in EXPLICIT_TOGGLE_TOOLS:
            if tset & names:
                return {"dispatch": "chat", "tier": ttier, "reason": f"{label} tool selected"}
        if voice_tts.is_voice_narration_request(text):
            return {"dispatch": "chat", "tier": "voice", "reason": "voice narration request"}
        if not BUILD_REQUEST.search(snippet) and (
            northcua_harness.is_desktop_task(text) or northcua_harness.is_browser_task(text)
        ):
            return {"dispatch": "chat", "reason": "desktop/browser task"}

        u = classify_unified(body, allow_fallback_catalog=True)
        if u["tools"]:
            _, _, lbl, _ = _brief_for_tools(set(u["tools"]))
            return {"dispatch": "chat", "tier": "deep", "reason": lbl}
        if has_code_history(messages):
            return {"dispatch": "chat", "reason": "existing chat with code"}
        if u["source"].startswith("unavailable:"):
            return {"dispatch": "chat", "reason": f"unified router unavailable ({u['source'].split(':', 1)[1]})"}

        route = u["route"]
        dispatch = "opencode" if route == "code_opencode" else "chat"
        if route == "deep" or (route == "code_chat" and u["domain"] == "3d_sim"):
            out_tier = "deep"
        elif route == "code_chat":
            out_tier = "think"
        else:
            out_tier = "fast"
        return {
            "dispatch": dispatch,
            "tier": out_tier,
            "shape": u["shape"],
            "domain": u["domain"] or route,
            "reason": f"unified route ({route}) in {u['ms']} ms ({u['source']})",
        }

    # --- decide() auto branch ---
    key = conversation_key(messages)
    with _lock:
        cached = _conversation_tier.get(key)
    if (not text or TRIVIAL.match(text)) and not has_image(content):
        if cached:
            return cached, "reused from this message's decision", False
        return ("think" if door == "anthropic" else "fast"), "default (no new text)", False

    if door == "openai" and (IMAGE_GEN_TOOLS & names) and has_image_gen_intent(body):
        _cache_tier(key, "fast")
        return "fast", "image generation request -> Flash GPU (generate_image -> ComfyUI)", True
    if door == "openai":
        for _tid, tset, ttier, label, fn_name, _sys in EXPLICIT_TOGGLE_TOOLS:
            if tset & names:
                if _post_tool_warm_fast(messages, tset):
                    return "fast", f"{label} post-tool reply (Flash GPU already warm)", True
                _cache_tier(key, ttier)
                return ttier, f"{label} tool selected -> Pro ({fn_name})", True

    u = None
    if door == "openai" and not has_image(content) and discover_custom_tools(body):
        u = classify_unified(body)
        if u["tools"]:
            _, _, lbl, _ = _brief_for_tools(set(u["tools"]))
            _cache_tier(key, "deep")
            return "deep", f"{lbl} -> Pro", True

    if door == "openai" and has_image(content):
        tier, reason = ("screen", "image + UI question") if SCREEN_WORDS.search(text) else ("fast", "image")
    elif door == "anthropic" and has_image(content) and SCREEN_WORDS.search(text) and not has_tool_history(messages):
        tier, reason = "screen", "screenshot + UI question"
    elif door == "openai" and has_code_history(messages):
        if THREED_WORDS.search(snippet) or SIM_3D_WORDS.search(snippet):
            tier, reason = "deep", "3D/simulation follow-up in a chat that holds code -> Pro (Qwen 4)"
        else:
            tier = cached if cached in ("think", "deep") else "think"
            reason = f"follow-up in a chat that already holds code, stays on {tier}"
    elif door == "openai" and (THREED_WORDS.search(snippet) or SIM_3D_WORDS.search(snippet)):
        dom = u["domain"] if (u and u["domain"]) else "3d_sim"
        tier, reason = "deep", f"smart coding ({dom}, 3D/simulation) -> Pro (Qwen 4)"
    elif DEEP_PHRASES.search(text):
        if door == "anthropic" or has_external_tools(body):
            tier, reason = "think", "explicit phrase (coding agent -> Qwen 4)"
        elif BUILD_REQUEST.search(snippet) or SOFTWARE_WORDS.search(text):
            is_3d = bool(THREED_WORDS.search(snippet) or SIM_3D_WORDS.search(snippet))
            tier = "deep" if is_3d else "think"
            reason = f"explicit phrase + smart coding ({'3d_sim' if is_3d else 'logic_ui'}) -> {tier}"
        else:
            tier, reason = "deep", "explicit phrase (complex query -> Pro)"
    elif THINK_PHRASES.search(text):
        tier, reason = "think", "explicit phrase"
    else:
        if u is None:
            u = classify_unified(body, include_tools=(door == "openai"))
        if u["source"].startswith("unavailable:"):
            why = u["source"].split(":", 1)[1]
            looks_code = bool(BUILD_REQUEST.search(snippet) or SOFTWARE_WORDS.search(snippet) or CODE_FENCE.search(text))
            if door == "openai" and gpu_busy_with(MODELS["think"]) and not looks_code:
                tier, reason = "fast", f"Unified router unavailable ({why}); GPU busy -> everyday fallback"
            else:
                tier, reason = "think", f"Unified router unavailable ({why})"
        elif door == "anthropic":
            route = u["route"]
            reason = f"Unified router said '{route}' in {u['ms']} ms ({u['source']})"
            if route == "fast" and has_tool_history(messages):
                tier = "think"
                reason += "; session already uses tools, stays on Qwen 4"
            elif route == "fast":
                tier = "fast"
            elif route == "deep" and not (BUILD_REQUEST.search(snippet) or SOFTWARE_WORDS.search(text)):
                tier = "deep"
            else:
                tier = "think"
        else:
            route = u["route"]
            base_why = f"Unified router said '{route}' in {u['ms']} ms ({u['source']})"
            if route == "fast":
                tier, reason = "fast", base_why
            elif route == "deep":
                tier, reason = "deep", f"{base_why}; complex query -> Pro (Qwen 4)"
            elif route == "code_quick":
                if is_loaded(lmstudio_models(), MODELS["code"]):
                    tier, reason = "code", f"{base_why}; quick code Q&A -> Qwen 4 (thinking off, already loaded)"
                else:
                    tier, reason = "fast", f"{base_why}; quick code Q&A -> Flash GPU"
            else:   # code_chat | code_opencode
                if u["domain"] == "3d_sim" or THREED_WORDS.search(snippet) or SIM_3D_WORDS.search(snippet):
                    tier, reason = "deep", f"{base_why}; smart coding (3d_sim) -> Pro (Qwen 4)"
                else:
                    tier, reason = "think", f"{base_why}; smart coding (logic_ui) -> Coding / Planning (Qwen 4)"

    _cache_tier(key, tier)
    return tier, reason, False


def route_check(body):
    """Fast CPU-only preflight for Open WebUI 'Auto': decides 'opencode' vs 'chat'. Never acquires GPU lock."""
    return _resolve_auto_route(body, "openai", preflight=True)


def decide(body, door):
    """(tier, reason, forced). tier None means pass through untouched; 'background' is housekeeping."""
    model = str(body.get("model", "")).lower()
    bare = model[6:] if model.startswith("local-") else model
    bare = TIER_ALIASES.get(bare, bare)
    if (door == "anthropic" and "haiku" in model) or bare == "background":
        return "background", "background call (titles, summaries)", False
    msgs = body.get("messages") or []
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    last_text = user_text(last.get("content")) if last else ""
    if door == "openai" and last and OPENWEBUI_TASK.match(last_text):
        return "background", "Open WebUI task (title, tags, follow-ups)", False
    first_sys = next((m for m in msgs if m.get("role") == "system"), None)
    if door == "openai" and first_sys and "You name conversations so the user can find them later" in user_text(first_sys.get("content")):
        return "background", "OpenCode title call", False
    if bare == "voice":
        return "voice", "forced by model name", True
    cua = computer_use_tools(body)
    if cua and bare != "screen":
        return "screen", f"computer-use loop ({cua}): NorthCUA", True
    if bare == MODELS["screen"]:
        return "screen", "NorthCUA picked directly", True
    if (
        door == "openai"
        and last_text
        and not is_coding_agent_tools(body)
        and not BUILD_REQUEST.search(last_text[:CLASSIFY_MAX_CHARS])
        and not has_code_history(msgs)
    ):
        if northcua_harness.is_desktop_task(last_text):
            return "screen", "explicit desktop request: Desktop Use (NorthCUA)", True
        if northcua_harness.is_browser_task(last_text):
            if northcua_harness.is_explicit_harness_request(last_text):
                return "screen", "explicit NorthCUA harness request: NorthCUA Harness", True
            return "screen", "explicit browser/NorthCUA request: Browser MCP (NorthCUA)", True
    if door == "openai" and bare in ("think", "code", "auto") and is_coding_agent_tools(body):
        return "think", f"coding agent ({bare}) -> Qwen 4 + {AGENT_THINK_BUDGET} think cap", True
    if bare in RETIRED_MODEL_REDIRECTS:
        target = RETIRED_MODEL_REDIRECTS[bare]
        return target, f"redirected retired {bare} -> {target}", True
    if bare in TIERS:
        return bare, "forced by model name", True
    raw_tier = RAW_MODEL_TIER.get(bare)
    if raw_tier and door == "openai" and OPENWEBUI_BUILTIN_MARK <= tool_names(body):
        return raw_tier, f"{bare} picked in Open WebUI: same protections as the {raw_tier} tier", True
    if door == "openai" and bare != "auto":
        return None, "passthrough", False
    if (
        door == "openai"
        and bare == "auto"
        and last_text
        and not is_coding_agent_tools(body)
        and not RAG_TEMPLATE.match(last_text)
        and voice_tts.is_voice_narration_request(last_text)
    ):
        return "voice", "voice narration request -> Podcast Voice Studio", True
    return _resolve_auto_route(body, door, preflight=False)


# ---------------------------------------------------------------- dispatch image tool rules
def _apply_image_tool_rules(body, door, entry, names):
    """Trim to generate_image/edit_image, guard Turn-2 repeat loops, and inject edit_image URL instructions."""
    names_kept = _filter_tools(body, entry, lambda n: n in IMAGE_GEN_TOOLS)
    msgs_cur = body.get("messages") or []
    urls = _chat_image_file_urls(msgs_cur)
    last_u_idx = next((i for i in range(len(msgs_cur) - 1, -1, -1) if msgs_cur[i].get("role") == "user"), None)
    last_u_txt = user_text(msgs_cur[last_u_idx].get("content")) if last_u_idx is not None else ""
    tail_msgs = msgs_cur[last_u_idx + 1:] if last_u_idx is not None else []
    img_call_ids = {
        tc.get("id")
        for m in tail_msgs if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
        if ((tc.get("function") or {}).get("name") or tc.get("name") or "") in IMAGE_GEN_TOOLS and tc.get("id")
    }
    saw_img_success = any(
        m.get("role") == "tool" and m.get("tool_call_id") in img_call_ids
        and re.search(r'"status"\s*:\s*"success"', str(m.get("content") or ""))
        for m in tail_msgs
    )
    rule_parts = []
    if img_call_ids and saw_img_success and not MULTI_IMAGE_REQUEST_RE.search(last_u_txt):
        body["tool_choice"] = "none"
        rule_parts.append(IMAGE_TOOL_DONE_SYSTEM)
    else:
        if names_kept:
            rule_parts.append(IMAGE_TOOL_CALL_SYSTEM)
        if "edit_image" in names_kept and urls:
            rule_parts.append(IMAGE_TOOL_EDIT_HINT.format(urls_json=json.dumps([urls[-1]])))
    if rule_parts:
        inject_system(body, door, " ".join(rule_parts))
    return names_kept


# ---------------------------------------------------------------- HTTP server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "local-router/3.0"

    def log_message(self, *args):
        pass

    def _json(self, status, obj, extra_headers=None):
        if getattr(self, "_sse_started", False):
            err = obj.get("error") if isinstance(obj, dict) else {"message": str(obj)}
            if not isinstance(err, dict):
                err = {"message": str(err)}
            self.close_connection = True
            if getattr(self, "_sse_door", "openai") == "anthropic":
                self._chunk(
                    b"event: error\ndata: "
                    + json.dumps({"type": "error", "error": err}, ensure_ascii=False).encode("utf-8")
                    + b"\n\n"
                )
                self._end_sse(send_done=False)
            else:
                self._chunk(b"data: " + json.dumps({"error": err}, ensure_ascii=False).encode("utf-8") + b"\n\n")
                self._end_sse(send_done=True)
            return
        data = json.dumps(obj, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status, door, message):
        if door == "anthropic":
            return self._json(status, {"type": "error", "error": {"type": "api_error", "message": message}})
        return self._json(status, {"error": {"message": message, "type": "router_error"}})

    def _chunk(self, data):
        self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def _end_sse(self, send_done=True):
        if send_done:
            self._chunk(b"data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _make_oai_emitter(self, model, tier="", cid=None, created=None):
        cid = cid or ("chatcmpl-" + uuid.uuid4().hex[:24])
        created = int(time.time()) if created is None else created

        def emit(delta=None, finish=None, usage=None, choices=None):
            obj = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": (
                    choices
                    if choices is not None
                    else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
                ),
            }
            if usage:
                obj["usage"] = usage
            self._chunk(b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n")

        return emit, cid, created

    def _is_openwebui_stream(self, door, body):
        if door != "openai" or not body.get("stream"):
            return False
        if is_internal_call(body) or has_external_tools(body) or has_structured_response_format(body):
            return False
        ua = (self.headers.get("User-Agent") or "").lower() if self.headers else ""
        return bool(OPENWEBUI_BUILTIN_MARK <= tool_names(body) or "aiohttp" in ua)

    def _ensure_sse_headers(self, tier="", model="", extra_headers=None):
        if getattr(self, "_sse_started", False):
            return
        self._sse_started = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        if tier:
            self.send_header("X-Router-Tier", str(tier))
        if model:
            self.send_header("X-Router-Model", str(model))
        for k, v in (extra_headers or {}).items():
            if k not in ("X-Router-Tier", "X-Router-Model"):
                self.send_header(k, str(v))
        self.end_headers()

    def _emit_sse_json(self, obj, tier="", model=""):
        self._ensure_sse_headers(tier=tier, model=model)
        self._chunk(b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n")

    def _emit_owui_selected_once(self, entry):
        sel = entry.pop("_owui_selected_model", None)
        if sel:
            self._emit_sse_json({"selected_model_id": sel}, tier=entry.get("tier", ""), model=entry.get("model", ""))

    def _emit_owui_preamble(self, entry):
        if not entry.get("_owui_stream"):
            entry.pop("_ui", None)
            entry.pop("_owui_selected_model", None)
            return {}
        self._emit_owui_selected_once(entry)
        ui_meta = entry.pop("_ui", None) or {}
        tier, model = entry.get("tier", ""), entry.get("model", "")
        for src_ev in ui_meta.get("sources") or []:
            self._emit_sse_json(src_ev, tier=tier, model=model)
        if ui_meta.get("embed_html"):
            self._emit_sse_json(rich_ui.embeds_event([ui_meta["embed_html"]]), tier=tier, model=model)
        return ui_meta

    def _clear_owui_loading_status(self, entry, ui_meta):
        if not entry.pop("_owui_loading_status", False):
            return
        tier, model = entry.get("tier", ""), entry.get("model", "")
        if ui_meta and ui_meta.get("status_done"):
            self._emit_sse_json(ui_meta["status_done"], tier=tier, model=model)
        else:
            self._emit_sse_json(rich_ui.status_event("Ready", done=True, hidden=True), tier=tier, model=model)

    def _emit_owui_fallback_photos(self, entry, ui_meta, answer_text):
        if not entry.get("_owui_stream") or not ui_meta or not ui_meta.get("visual_topic"):
            return
        imgs = ui_meta.get("verified_images") or []
        if len(imgs) < 2:
            return
        tier, model = entry.get("tier", ""), str(entry.get("model") or "")
        resolved_text = rich_ui.resolve_photo_refs(answer_text or "", imgs)
        used = set(rich_ui.extract_markdown_image_urls(resolved_text))
        if len(used) < 2 and len(resolved_text) >= 180:
            unused = [im for im in imgs if im.get("url") and im["url"] not in used]
            want_extra = min(len(unused), 2 if (len(used) == 0 or len(imgs) >= 3) else 1)
            if want_extra > 0:
                extra_lines = []
                for im in unused[:want_extra]:
                    cap = re.sub(r"^Source \[\d+\]\s*—\s*", "", str(im.get("description") or "Related photo")).replace("]", "")[:120]
                    extra_lines.append(f"![{cap}]({im['url']})")
                md_extra = "\n\n" + " ".join(extra_lines) + "\n"
                self._emit_sse_json(
                    {
                        "id": "chatcmpl-photo-supp",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": md_extra}, "finish_reason": None}],
                    },
                    tier=tier, model=model,
                )

    def _refused(self):
        reason = local_guard.refuse_reason(self.headers)
        if reason:
            log(f"REFUSED {self.command} {self.path[:80]} from {self.client_address[0]}: {reason}")
            self.close_connection = True
            self._json(403, {"error": {"message": f"forbidden: {reason}", "type": "forbidden"}})
        return bool(reason)

    def do_GET(self):
        if self._refused():
            return
        path = self.path.split("?")[0].rstrip("/")
        models = lmstudio_models()
        if path in ("", "/health"):
            tiers = {t: plan(t, models)[0] + (" + thinking" if plan(t, models)[1] else "") for t in TIERS}
            comfy_ok, voice_ok = _cached_sidecar_available()
            tiers["image"] = "qwen-image-2.1 via ComfyUI" + ("" if comfy_ok else " (ComfyUI not running)")
            tiers["voice"] = "Qwen3-TTS 1.7B" + ("" if voice_ok else " (voice-tts not running)")
            with _gpu:
                gpu_snap = dict(_gpu_state)
                cpu_snap = _cpu_inflight
            with _lock:
                recent_snap = list(_recent)[::-1]
            self._json(200, {
                "status": "ok", "uptime_s": int(time.time() - _started), "tiers": tiers,
                "gpu": gpu_snap, "cpu_inflight": cpu_snap,
                "web": {"tavily_key": web_search.has_key(), "this_month": web_search.usage_this_month()},
                "loaded": [m for m, s in models.items() if s == "loaded"],
                "recent_decisions": recent_snap,
            })
        elif path == "/v1/models":
            now = int(_started)
            names = (
                ["auto", *TIERS, "voice", "background"]
                + [f"local-{t}" for t in ("auto", *TIERS, "voice", "background")]
                + list(models)
                + ["qwen-image-2.1"]
            )
            self._json(200, {
                "object": "list", "has_more": False,
                "data": [
                    {
                        "id": n, "name": MODEL_LABELS.get(n, n), "object": "model", "type": "model",
                        "display_name": MODEL_LABELS.get(n, n), "created": now, "created_at": now,
                        "owned_by": "lmstudio" if n in models else "router",
                    }
                    for n in names
                ],
            })
        else:
            self._error(404, "openai", f"not found: {self.path}")

    def do_POST(self):
        self._sse_started = False
        self._sse_door = "openai"
        if self._refused():
            return
        path = self.path.split("?")[0]
        door = "anthropic" if path.startswith("/v1/messages") else "openai"
        try:
            content_len = int(self.headers.get("Content-Length") or 0)
            if content_len < 0:
                raise ValueError("negative Content-Length")
        except ValueError as e:
            return self._error(400, door, f"bad Content-Length: {e}")
        raw_bytes = self.rfile.read(content_len)
        if path.startswith("/v1/images/edits"):
            try:
                fields, images = _parse_images_edit_request(self.headers.get("Content-Type"), raw_bytes)
            except Exception as e:
                return self._error(400, door, f"bad image edit request: {e}")
            return self._image_edits(fields, images)
        try:
            body = json.loads(raw_bytes or b"{}")
        except Exception as e:
            return self._error(400, door, f"bad JSON: {e}")
        if not isinstance(body, dict):
            return self._error(400, door, "JSON body must be an object")

        if path == "/route-check":
            return self._json(200, route_check(body))
        if path.startswith("/v1/messages/count_tokens"):
            return self._json(200, {"input_tokens": max(1, estimate_tokens(body))})
        if path.startswith("/v1/images/generations"):
            return self._images(body)
        if path.startswith("/v1/audio/speech"):
            return self._audio_speech(body)
        if path.startswith("/v1/web/search"):
            try:
                results = web_search.openwebui_results(str(body.get("query") or ""), body.get("count"))
            except Exception as e:
                log(f"web search for Open WebUI failed: {e}")
                return self._json(502, {"error": str(e)[:300]})
            log(json.dumps({"tier": "web-search", "query": str(body.get("query"))[:120],
                            "results": len(results), "time": time.strftime("%H:%M:%S")}))
            return self._json(200, results)
        if not (path.startswith("/v1/messages") or path.startswith("/v1/chat/completions")
                or path.startswith("/v1/embeddings")):
            return self._error(404, door, f"not found: {path}")
        if path.startswith("/v1/chat/completions"):
            is_voice, voice_reason = is_voice_chat_request(body, door)
            if is_voice:
                return self._forward_voice_chat(body, voice_reason)
        try:
            return self._route(path, door, body)
        except GpuBusyTimeout as e:
            return self._error(503, door, str(e))

    # -- routing & dispatch
    def _route(self, path, door, body):
        if path.startswith("/v1/embeddings"):
            with gpu_llm_slot(str(body.get("model") or "embeddings")):
                return self._forward(path, body, {"tier": "embeddings", "reason": "passthrough"})

        asked = body.get("model")
        tier, reason, forced = decide(body, door)
        excerpts = add_code_excerpts(body) if door == "openai" and not has_external_tools(body) else None
        notice = None
        use_3d_coder, direct_3d_model = False, THREED_CODER_PREFIX
        is_direct_3d = tier is None and str(body.get("model") or "").startswith(THREED_CODER_PREFIX)
        if (
            door == "openai"
            and (is_direct_3d or (tier == "3d" and installed(lmstudio_models(), THREED_CODER_PREFIX)))
            and (not body.get("tools") or OPENWEBUI_BUILTIN_MARK <= tool_names(body))
        ):
            if not has_code_history(body.get("messages") or []):
                use_3d_coder = True
                raw_m = str(body.get("model") or "")
                direct_3d_model = raw_m if raw_m.startswith(THREED_CODER_PREFIX) else THREED_CODER_PREFIX
                tier, forced = "3d", True
            else:
                tier, forced = "think", True
                reason = "3D coder / 3D scene follow-up in a chat that already holds code: Coding / Planning (Qwen 4)"
                notice = THREED_FOLLOWUP_NOTICE
        if tier is None:
            target = str(body.get("model") or "")
            if target in CPU_MODELS:
                with cpu_slot(target):
                    return self._forward(path, body, {"asked": asked, "tier": "passthrough", "reason": reason})
            with gpu_llm_slot(target) as waited:
                return self._forward(
                    path, body,
                    {"asked": asked, "tier": "passthrough", "reason": reason,
                     **({"waited_s": waited} if waited >= 1 else {})},
                )

        tier, reason = fit_context(body, tier, reason, forced)
        models = lmstudio_models()
        model, thinking, budget, note = plan(tier, models, door)
        if use_3d_coder:
            model, thinking, budget = direct_3d_model, True, THREED_CODER_BUDGET
            reason = f"3D coder ({model}): thinking cap {THREED_CODER_BUDGET} tokens, stall watchdog"
            note = ""

        # Warm-stay Qwen 4 & Gemma opt-in thinking (only on OpenAI door fast tier)
        warm_stay_qwen4 = False
        if (
            door == "openai"
            and tier == "fast"
            and model == MODELS["fast"]
            and not has_image_gen_intent(body)
        ):
            msgs_u = body.get("messages") or []
            last_u = next((m for m in reversed(msgs_u) if m.get("role") == "user"), None)
            u_content = last_u.get("content") if last_u else ""
            u_txt = user_text(u_content)
            wants_think = (
                not has_structured_response_format(body)
                and (
                    THINK_PHRASES.search(u_txt)
                    or DEEP_PHRASES.search(u_txt)
                    or (has_image(u_content) and VISION_THINK_RE.search(u_txt))
                )
            )
            if not forced and is_loaded(models, MODELS["deep"]) and not is_loaded(models, MODELS["fast"]):
                model = MODELS["deep"]
                if wants_think and not PERSONAL_OWUI_TOOLS_RE.search(u_txt):
                    tier, thinking, budget = "deep", True, DEEP_BUDGET
                    reason = f"{reason}; warm-stay Qwen 4 thinking (vision/explicit)"
                else:
                    thinking, budget, warm_stay_qwen4 = False, None, True
                    note = (note + "; " if note else "") + "warm-stay on Qwen 4 (non-thinking, no swap)"
            elif wants_think:
                thinking, budget = True, None
                note = (note + "; " if note else "") + "Gemma native thinking (vision/explicit)"

        if thinking and budget:
            if door == "anthropic" and body.get("tools"):
                budget = max(budget, AGENT_THINK_BUDGET)
                note = (note + "; " if note else "") + f"agent thinking budget {budget}"
            elif door == "openai" and is_coding_agent_tools(body):
                budget = AGENT_THINK_BUDGET
                note = (note + "; " if note else "") + f"agent thinking budget {budget}"
            elif door == "openai" and (ib := next((v for k, v in _INTERNAL_BUDGETS.items() if body.get(k)), None)):
                budget, ib_label = ib
                note = (note + "; " if note else "") + f"{ib_label} thinking budget {budget}"
            elif door == "openai" and (sel := select_custom_tools(body))["tools"] and sel["budget"]:
                budget = sel["budget"]
                note = (note + "; " if note else "") + f"{sel['label'].lower()} thinking budget {budget}"

        entry_tier = "3d-coder" if use_3d_coder else tier
        entry = {
            "asked": asked, "tier": entry_tier, "model": model, "thinking": thinking,
            "reason": reason + (f"; {note}" if note else ""),
            "swap": bool(models) and not is_loaded(models, model),
        }
        if excerpts:
            entry["excerpts"] = excerpts
        if notice:
            entry["_notice"] = notice

        busy = gpu_busy_with(model) if door == "openai" and not forced else None
        if (
            busy
            and tier not in ("screen", "3d", "flash", "background")
            and not is_coding_request(tier, reason)
            and installed(models, FLASH_MODEL)
            and estimate_tokens(body) + REPLY_ROOM["flash"] <= CONTEXT_WINDOW["flash"]
        ):
            entry["_notice"] = FLASH_NOTICE.format(busy=MODEL_LABELS.get(busy, busy))
            tier, model, thinking, budget = "flash", FLASH_MODEL, False, None
            entry.update(
                tier=tier, model=model, thinking=False, swap=False,
                reason=entry["reason"] + f"; GPU busy with {busy}: redirected to Flash (CPU)",
            )
        if (
            tier == "background"
            and estimate_tokens(body) + len(json.dumps(body.get("tools", ""))) / 3.5 <= BACKGROUND_LFM_MAX_TOKENS
            and installed(models, ROUTER_MODEL)
        ):
            model = entry["model"] = ROUTER_MODEL
            entry["reason"] = "background call (titles, tags, follow-ups) on LFM3 (CPU, never swaps a GPU model)"
            entry["swap"] = False
            for k in ("max_tokens", "max_completion_tokens"):
                if body.get(k):
                    body[k] = min(int(body[k]), 2048)
            if not body.get("max_tokens") and not body.get("max_completion_tokens"):
                body["max_tokens"] = 2048
        if model in CPU_LOAD and models and not is_loaded(models, model):
            ensure_cpu_models(f"{model} needed now")
            entry["reloaded"] = model

        owui_stream = tier != "background" and self._is_openwebui_stream(door, body)
        if owui_stream:
            entry["_owui_stream"] = True
            if str(asked or "").lower() in ("auto", "local-auto"):
                entry["_owui_selected_model"] = (
                    "warm-qwen4" if (warm_stay_qwen4 and tier == "fast" and model == MODELS["deep"]) else tier
                )

        def _live_status(ev):
            if owui_stream:
                self._emit_owui_selected_once(entry)
                self._emit_sse_json(ev, tier=entry["tier"], model=model)

        live = add_live_info(
            body, door, tier, reason, model, models,
            on_status=_live_status if owui_stream else None,
            rich_citations=owui_stream,
        )
        if live:
            entry.update(live)

        entered = model
        if owui_stream and entered not in CPU_MODELS:
            tier_label = MODEL_LABELS.get(tier) or MODEL_LABELS.get(entered, entered)
            load_msg = (
                f"⏳ Waiting for GPU, then loading {tier_label}…" if gpu_busy_with(entered)
                else (f"🔄 Loading {tier_label} into VRAM…" if entry.get("swap") else "")
            )
            if load_msg:
                self._emit_owui_selected_once(entry)
                self._emit_sse_json(rich_ui.status_event(load_msg, done=False), tier=entry["tier"], model=entered)
                entry["_owui_loading_status"] = True

        if entered in CPU_MODELS:
            with cpu_slot(entered):
                return self._dispatch(path, door, body, tier, model, thinking, budget, models, entry)
        with gpu_llm_slot(entered) as waited:
            if waited >= 1:
                entry["waited_s"] = waited
            return self._dispatch(path, door, body, tier, model, thinking, budget, models, entry)

    def _dispatch(self, path, door, body, tier, model, thinking, budget, models, entry):
        names = tool_names(body)
        is_owui = door == "openai" and OPENWEBUI_BUILTIN_MARK <= names
        orig_owui_terminal = is_owui and OPEN_TERMINAL_MARK <= names

        if door == "openai" and names:
            if tier == "screen":
                if is_owui:
                    names = _filter_tools(
                        body, entry,
                        lambda n: bool(GUI_TOOL.search(n.split("__")[-1]))
                        and not (orig_owui_terminal and n.lower() in OPEN_TERMINAL_GUI_TOOLS),
                    )
            else:
                toggle_hit = next((item for item in EXPLICIT_TOGGLE_TOOLS if item[1] & names), None)
                if is_owui and (IMAGE_GEN_TOOLS & names) and has_image_gen_intent(body):
                    names = _apply_image_tool_rules(body, door, entry, names)
                elif toggle_hit is not None:
                    _, tset, _, _, _, sys_p = toggle_hit
                    names = _filter_tools(body, entry, lambda n, s=tset: n in s)
                    inject_system(body, door, sys_p)
                elif not is_coding_agent_tools(body) and (sel := select_custom_tools(body))["tools"]:
                    names = _filter_tools(body, entry, lambda n, s=sel["tools"]: n in s)
                    if sel["system"]:
                        inject_system(body, door, sel["system"])
                elif tier in ("fast", "flash") and OPENWEBUI_BUILTIN_MARK <= names:
                    last_u_msg = next((m for m in reversed(body.get("messages") or []) if m.get("role") == "user"), None)
                    last_u_txt = user_text(last_u_msg.get("content")) if last_u_msg else ""
                    if tier == "fast" and PERSONAL_OWUI_TOOLS_RE.search(last_u_txt):
                        names = _filter_tools(body, entry, lambda n: n in OWUI_PERSONAL_TOOL_NAMES)
                    else:
                        names = _filter_tools(body, entry, lambda _n: False)
                elif thinking and budget and OPENWEBUI_BUILTIN_MARK <= names:
                    # Drop Open WebUI built-ins so capped-thinking translation can apply cleanly.
                    names = _filter_tools(body, entry, lambda _n: False)

        if orig_owui_terminal:
            strip_dropped_open_terminal_prompt(body)

        if tier == "screen" and door == "openai":
            if str(entry.get("asked") or "").lower() != "local-screen":
                last_u = next((m for m in reversed(body.get("messages") or []) if m.get("role") == "user"), None)
                u_content = last_u.get("content") if last_u else ""
                runner_mode, headed_h = northcua_harness.should_run_browser_loop(
                    body, user_text(u_content), has_image(u_content)
                )
                if runner_mode == "desktop":
                    return self._forward_desktop(body, model, entry)
                if runner_mode == "harness":
                    return self._forward_harness(body, model, headed_h, entry)
                if runner_mode == "playwright":
                    return self._forward_browser_mcp(body, model, headed_h, entry)
                only_h_tools = (
                    not body.get("tools")
                    or northcua_harness.has_only_harness_tools(body)[0]
                    or northcua_harness.has_only_desktop_tools(body)
                    or northcua_harness.has_openwebui_playwright_tools(body)[0]
                )
                if only_h_tools and northcua_harness.has_prior_browsing_turn(body.get("messages") or []):
                    entry["harness"] = "skipped (follow-up answered from chat)"
                if body.get("tools") and only_h_tools:
                    body.pop("tools", None)
                    body.pop("tool_choice", None)
            if body.get("tools"):
                today = web_search.today_text()
                sys_msgs = [
                    user_text(m.get("content")) for m in (body.get("messages") or [])
                    if m.get("role") in ("system", "developer")
                ]
                if not sys_msgs:
                    inject_system(body, door, BROWSER_AGENT_SYSTEM.format(today=today))
                    entry["brief"] = "browser agent"
                elif not any(today in s for s in sys_msgs):
                    inject_system(body, door, f"Today is {today}; work out relative dates from it.")
            saved = shrink_tool_pages(body)
            if saved:
                entry["pages_shrunk_kb"] = saved // 1024

        if door == "anthropic":
            prepare_anthropic(body, tier, model, thinking, budget)
            return self._forward(path, body, entry)

        if entry.get("tier") == "3d-coder":
            if not any(m.get("role") in ("system", "developer") for m in (body.get("messages") or [])):
                inject_system(body, "openai", THREED_CODER_SYSTEM)
            body["max_tokens"] = max(int(body.get("max_tokens") or 0), THREED_CODER_BUDGET + THREED_CODER_ANSWER_TOKENS)
            body.pop("max_completion_tokens", None)
            entry["translated"] = "openai->anthropic for thinking cap"
            return self._forward_translated(body, model, THREED_CODER_BUDGET, entry)

        if has_structured_response_format(body):
            prepare_openai(body, tier, model, thinking)
            return self._forward(path, body, entry)
        if thinking and budget and (not body.get("tools") or has_external_tools(body)):
            self._coding_brief(body, tier, entry)
            entry["translated"] = "openai->anthropic for thinking cap" + (" + tools" if body.get("tools") else "")
            return self._forward_translated(body, model, budget, entry)
        self._coding_brief(body, tier, entry)
        prepare_openai(body, tier, model, thinking)
        return self._forward(path, body, entry)

    @staticmethod
    def _coding_brief(body, tier, entry):
        if is_internal_call(body) or has_external_tools(body):
            return
        if not needs_coding_brief(tier, entry.get("reason", "")):
            return
        msgs = body.get("messages") or []
        last_u = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
        last_txt = user_text(last_u.get("content")) if last_u else ""
        if (
            tier in ("deep", "think")
            and THREED_WORDS.search(last_txt[:CLASSIFY_MAX_CHARS])
            and not any(THREED_SYSTEM[:60] in user_text(m.get("content")) for m in msgs if m.get("role") in ("system", "developer"))
        ):
            inject_system(body, "openai", THREED_SYSTEM)
        long_html = html_files.find_latest_html(msgs, min_lines=LONG_CODE_SURGICAL_LINES)
        if long_html:
            inject_system(body, "openai", CODING_SURGICAL_SYSTEM)
            entry["brief"] = f"surgical patch ({long_html.count(chr(10)) + 1}L base)"
        else:
            inject_system(body, "openai", CODING_CHAT_SYSTEM)
            entry["brief"] = "complete files"

    # -- sidecar helpers (ComfyUI image & Podcast Voice Studio TTS)
    @staticmethod
    def _record_sidecar(entry, started, status, **extra):
        entry.update(time=time.strftime("%H:%M:%S"), status=status, seconds=round(time.time() - started, 1), **extra)
        with _lock:
            _recent.append(entry)
        if entry.get("swap"):
            _invalidate_model_state()
        log(json.dumps(entry))

    def _run_comfy_image_job(self, entry, n, run_one):
        started = time.time()
        if not comfy_images.available():
            return self._error(503, "openai", "ComfyUI is not running on 127.0.0.1:8188 (start-llm-stack.ps1 starts it)")
        data, status = [], 200
        try:
            with image_slot() as gpu_note:
                entry["gpu"] = gpu_note
                try:
                    for _ in range(n):
                        png, info = run_one()
                        item = {"b64_json": base64.b64encode(png).decode()}
                        if info.get("enhanced_prompt"):
                            item["revised_prompt"] = str(info["enhanced_prompt"])[:4000]
                        data.append(item)
                        for k in ("width", "height", "steps", "seed", "source_images"):
                            if k in info:
                                entry[k] = info[k]
                except Exception as e:
                    status, entry["error"] = 500, f"{e.__class__.__name__}: {e}"[:400]
        except GpuBusyTimeout as e:
            status, entry["error"] = 503, str(e)[:400]
        self._record_sidecar(entry, started, status, images=len(data))
        if status != 200:
            return self._error(status, "openai", entry["error"])
        return self._json(200, {"created": int(time.time()), "data": data})

    def _images(self, body):
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return self._error(400, "openai", "prompt is required")
        try:
            n = max(1, min(int(body.get("n") or 1), 4))
            kw = _image_kwargs(body)
        except (ValueError, TypeError) as e:
            return self._error(400, "openai", f"invalid image parameter: {e}")
        entry = {"asked": body.get("model"), "tier": "image", "model": "qwen-image-2.1", "prompt": prompt[:120]}
        return self._run_comfy_image_job(entry, n, lambda: comfy_images.generate(prompt, **kw))

    def _image_edits(self, body, images):
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return self._error(400, "openai", "prompt is required")
        if not images:
            return self._error(400, "openai", "at least one source image is required")
        try:
            n = max(1, min(int(body.get("n") or 1), 4))
            kw = _image_kwargs(body)
            edit_kw = {k: kw[k] for k in ("size", "steps", "seed", "negative", "unet", "text_encoder", "prefix") if kw[k] is not None}
            if body.get("resolution") not in (None, ""):
                edit_kw["resolution"] = int(body["resolution"])
        except (ValueError, TypeError) as e:
            return self._error(400, "openai", f"invalid image edit parameter: {e}")
        entry = {"asked": body.get("model"), "tier": "image-edit", "model": "qwen-image-2.1",
                 "prompt": prompt[:120], "source_images": len(images)}
        return self._run_comfy_image_job(entry, n, lambda: comfy_images.edit(prompt, images, **edit_kw))

    def _audio_speech(self, body):
        started = time.time()
        if not voice_tts.available():
            return self._error(503, "openai", "Voice TTS server is not running on 127.0.0.1:8945 (start-llm-stack.ps1 starts it)")
        entry = {"asked": body.get("model"), "tier": "audio-speech", "model": "voice-tts"}
        try:
            with voice_slot() as gpu_note:
                entry["gpu"] = gpu_note
                try:
                    st, ctype, raw = voice_tts.speech_bytes(body)
                except Exception as e:
                    self._record_sidecar(entry, started, 500, error=str(e)[:200])
                    return self._error(500, "openai", f"Voice TTS failed: {e}")
        except GpuBusyTimeout as e:
            self._record_sidecar(entry, started, 503, error=str(e)[:200])
            return self._error(503, "openai", str(e))
        self._record_sidecar(entry, started, st, bytes=len(raw))
        if st != 200:
            return self._error(st, "openai", raw.decode("utf-8", "replace")[:300])
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    @staticmethod
    def _resolve_story_input(messages):
        return voice_tts.resolve_story_input(messages, user_text_fn=user_text)

    def _forward_voice_chat(self, body, reason):
        started = time.time()
        stream = bool(body.get("stream"))
        story_input = self._resolve_story_input(body.get("messages") or [])
        entry = {"asked": body.get("model"), "tier": "voice", "model": "Qwen3-TTS 1.7B", "reason": reason}
        if not voice_tts.available() and not stream:
            msg = ("⚠️ **Voice TTS server is not running** on `127.0.0.1:8945`. "
                   "Run the `LM Studio - start LLM stack` task or `%USERPROFILE%\\AI\\voice-tts\\run.ps1`.")
            return self._json(200, {
                "id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion",
                "created": int(time.time()), "model": "voice",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": msg}}],
            })
        emit, cid, created = self._make_oai_emitter("voice", tier="voice")

        def _send_voice_err(code, err_text):
            try:
                if stream:
                    emit({"content": f"⚠️ **Voice narration error:** {err_text}"})
                    emit({}, "stop")
                    self._end_sse(send_done=True)
                else:
                    self._error(code, "openai", str(err_text))
            except Exception:
                pass

        status = 200
        try:
            if stream:
                self._ensure_sse_headers(tier="voice", model="voice")
                if self._is_openwebui_stream("openai", body) and str(entry.get("asked") or "").lower() in ("auto", "local-auto"):
                    self._emit_sse_json({"selected_model_id": "voice"}, tier="voice", model="voice")
                emit({"role": "assistant", "content": ""})
                if not voice_tts.available():
                    emit({"content": "⚠️ **Voice TTS server is not running** on `127.0.0.1:8945`."})
                    emit({}, "stop")
                    self._end_sse(send_done=True)
                    return
                emit({"reasoning_content": "Freeing GPU VRAM for voice cloning...\n"})

            with voice_slot() as gpu_note:
                entry["gpu"] = gpu_note
                res = voice_tts.narrate_stream(
                    {"text": story_input},
                    on_progress=(lambda m: emit({"reasoning_content": m + "\n"})) if stream else None,
                    should_stop=lambda: _socket_disconnected(self.connection),
                )

            answer = voice_tts.format_narration_markdown(res)
            entry.update(language=res.get("language"), words=res.get("word_count"),
                         chunks=res.get("chunk_count"), tracks=len(res.get("tracks") or []))
            if not stream:
                self._json(200, {
                    "id": cid, "object": "chat.completion", "created": created, "model": "voice",
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer}}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }, {"X-Router-Tier": "voice"})
            else:
                emit({"content": answer})
                emit({}, "stop")
                self._end_sse(send_done=True)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection, status = True, "200 (client disconnected)"
        except GpuBusyTimeout as e:
            self.close_connection, status, entry["error"] = True, 503, str(e)[:200]
            _send_voice_err(503, e)
        except Exception as e:
            self.close_connection = True
            if "cancelled by client" in str(e).lower():
                status = "200 (client disconnected)"
            else:
                status = f"failed: {e.__class__.__name__}: {e}"
                _send_voice_err(500, e)
        self._record_sidecar(entry, started, status, stream=stream)

    # -- shared upstream connection & post-stream pipeline
    def _open_upstream(self, path, payload, headers, model, door, entry):
        """Open upstream LM Studio request with disconnect watcher, 1x 5xx retry, and SSE-safe error handling."""
        conn = http.client.HTTPConnection(LMSTUDIO_HOST, LMSTUDIO_PORT, timeout=UPSTREAM_TIMEOUT_S)
        wait_done = threading.Event()
        client_aborted = [False]
        conn_ref = [conn]
        client_sock = self.connection

        def _watch_client():
            while not wait_done.wait(0.25):
                if _socket_disconnected(client_sock):
                    client_aborted[0] = True
                    northcua_harness._close_http_conn(conn_ref[0])
                    break

        threading.Thread(target=_watch_client, daemon=True, name="upstream-disconnect-watch").start()
        status = "?"
        try:
            conn.request("POST", path, payload, headers)
            resp = conn.getresponse()
            status = resp.status
            if resp.status >= 500:
                _invalidate_model_state()
                raw = resp.read()
                log(f"UPSTREAM {resp.status} before any output (model {model}), retrying in "
                    f"{RETRY_WAIT_S} s: {raw[:300].decode('utf-8', 'replace')}")
                conn.close()
                time.sleep(RETRY_WAIT_S)
                if client_aborted[0]:
                    raise ConnectionAbortedError("client disconnected before retry")
                conn = http.client.HTTPConnection(LMSTUDIO_HOST, LMSTUDIO_PORT, timeout=UPSTREAM_TIMEOUT_S)
                conn_ref[0] = conn
                conn.request("POST", path, payload, headers)
                resp = conn.getresponse()
                status = f"{resp.status} (after retry)"
            if resp.status == 404 or resp.status >= 500:
                _invalidate_model_state()
            if resp.status >= 400:
                raw = resp.read()
                wait_done.set()
                log(f"UPSTREAM ERROR {status} (model {model}): {raw[:600].decode('utf-8', 'replace')}")
                hdrs = {"X-Router-Tier": str(entry.get("tier")), "X-Router-Model": str(entry.get("model", model))}
                err_msg = readable_upstream_error(raw, model)
                err_obj = (
                    {"type": "error", "error": {"type": "upstream_error", "message": err_msg}}
                    if door == "anthropic"
                    else {"error": {"message": err_msg, "type": "upstream_error"}}
                )
                self._json(502 if resp.status >= 500 else resp.status, err_obj, hdrs)
                if getattr(self, "_sse_started", False):
                    self.close_connection = True
                conn.close()
                return None, None, status, wait_done, client_aborted
            return conn, resp, status, wait_done, client_aborted
        except Exception:
            wait_done.set()
            try:
                conn.close()
            except Exception:
                pass
            if client_aborted[0]:
                raise ConnectionAbortedError("client disconnected")
            raise

    def _finalize_oai_stream(self, body, model, entry, ui_meta, answer_text, *, photo_rw=None, saw_tool_calls=False, emit_delta):
        """Post-stream flush: photo tail -> clear loading pill -> HTML check/auto-repair -> fallback photos."""
        if photo_rw is not None:
            rem = photo_rw.flush()
            if rem:
                answer_text += rem
                emit_delta(rem)
        self._clear_owui_loading_status(entry, ui_meta)
        low = (answer_text or "").lower()
        if not saw_tool_calls and ("</html>" in low or ">>>>>>> replace" in low):
            status_fn = (
                (lambda ev_obj: self._emit_sse_json(ev_obj, tier=entry.get("tier", ""), model=model))
                if entry.get("_owui_stream")
                else None
            )
            foot = self._html_footer_with_repair(
                body, answer_text, model, entry, emit_fn=emit_delta, status_fn=status_fn
            )
            if foot:
                emit_delta(foot)
        self._emit_owui_fallback_photos(entry, ui_meta, answer_text)
        return answer_text

    def _emit_usage(self, model, in_tokens, out_tokens, written_chars, body, started, first_token_at, entry,
                    ended=None, emit=None, finish=None):
        """Compute token usage stats (estimating missing counts) and optionally emit an OpenAI usage chunk."""
        if (out_tokens <= 0 and written_chars > 0) or in_tokens <= 0:
            entry["tokens_estimated"] = True
        eff_in = in_tokens if in_tokens > 0 else estimate_tokens(body)
        eff_out = out_tokens if out_tokens > 0 else (max(1, int(written_chars / 3.8)) if written_chars > 0 else 0)
        if eff_out <= 0 and finish is None:
            return None
        stats = _build_usage_stats(eff_in, max(eff_out, 1 if finish is not None else 0), started, first_token_at, entry, ended=ended)
        if emit is not None:
            if finish is not None:
                emit({}, finish, usage=stats)
            else:
                emit(choices=[], usage=stats)
        return stats

    def _finish_accounting(self, entry, body, payload, started, status, *, in_tokens=0, out_tokens=0, out_chars=0):
        if not (entry.get("input_tokens") or entry.get("output_tokens")) and (in_tokens or out_tokens or out_chars):
            entry["input_tokens"] = in_tokens or estimate_tokens(body)
            if out_tokens or out_chars:
                entry["output_tokens"] = out_tokens or max(1, int(out_chars / 3.8))
            entry["tokens_estimated"] = True
        self._record(entry, body, payload, started, status)

    @staticmethod
    def _set_idle_timeout(conn):
        if conn.sock and hasattr(conn.sock, "settimeout"):
            try:
                conn.sock.settimeout(STREAM_IDLE_S)
            except OSError:
                pass

    def _emit_stall_error(self, model, is_anth_stream=False):
        msg = STALL_WATCHDOG_MSG.format(minutes=STREAM_IDLE_S // 60)
        log(f"WATCHDOG: {model} gave no output for {STREAM_IDLE_S} s, request ended")
        self.close_connection = True
        if is_anth_stream:
            self._chunk(b"event: error\ndata: " + json.dumps({"type": "error", "error": {"type": "model_stalled", "message": msg}}).encode() + b"\n\n")
        else:
            self._chunk(b"data: " + json.dumps({"error": {"message": msg, "type": "model_stalled"}}).encode() + b"\n\n")
        return "stalled (watchdog)"

    def _handle_stream_exception(self, exc, door_err, status, client_aborted):
        self.close_connection = True
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)) or client_aborted[0]:
            return f"{status} (client disconnected)"
        try:
            self._error(502, door_err, f"LM Studio unreachable or failed: {exc}")
        except Exception:
            pass
        return f"failed: {exc.__class__.__name__}: {exc}"

    # -- plain proxy (streams whatever LM Studio sends)
    def _forward(self, path, body, entry):
        started = time.time()
        if body.get("stream") and path.startswith("/v1/chat/completions"):
            body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        payload = json.dumps(body).encode()
        door_err = "anthropic" if path.startswith("/v1/messages") else "openai"
        headers = {"Content-Type": "application/json"}
        if door_err == "anthropic":
            headers["anthropic-version"] = self.headers.get("anthropic-version", "2023-06-01")
        model = str(entry.get("model", body.get("model", "")))
        status, conn, wait_done, client_aborted = "?", None, None, [False]
        in_tokens, out_tokens, out_chars = 0, 0, 0
        try:
            conn, resp, status, wait_done, client_aborted = self._open_upstream(
                path, payload, headers, body.get("model"), door_err, entry
            )
            if resp is None:
                self._record(entry, body, payload, started, status)
                return
            if not getattr(self, "_sse_started", False):
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.getheader("Content-Type", "application/json"))
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("X-Router-Tier", str(entry.get("tier")))
                self.send_header("X-Router-Model", model)
                self.end_headers()
                if body.get("stream"):
                    self._sse_started = True
                    self._sse_door = door_err

            is_oai_stream = bool(body.get("stream")) and door_err != "anthropic"
            is_anth_stream = bool(body.get("stream")) and door_err == "anthropic"
            ui_meta = self._emit_owui_preamble(entry) if is_oai_stream else {}
            notice = entry.pop("_notice", None)
            if notice and body.get("stream"):
                emit_n, _, _ = self._make_oai_emitter(str(body.get("model")), cid="chatcmpl-flash-notice")
                emit_n({"role": "assistant", "content": notice})
            elif notice:
                raw = resp.read()
                wait_done.set()
                try:
                    obj = json.loads(raw)
                    ni, no = token_ledger.usage_counts(obj.get("usage"))
                    if ni:
                        entry["input_tokens"] = ni
                    if no:
                        entry["output_tokens"] = no
                    msg = obj["choices"][0]["message"]
                    msg["content"] = notice + (msg.get("content") or "")
                    raw = json.dumps(obj).encode()
                except (ValueError, KeyError, IndexError, TypeError):
                    pass
                self._chunk(raw)
                self._end_sse(send_done=False)
                conn.close()
                self._record(entry, body, payload, started, status)
                return

            body_copy = bytearray() if not body.get("stream") else None
            sse_buf, got_output, first_token_at = b"", False, None
            out_text_parts = []
            photo_rw = (
                rich_ui.PhotoStreamRewriter(ui_meta.get("verified_images"))
                if is_oai_stream and entry.get("_owui_stream") and ui_meta.get("verified_images")
                else None
            )
            saw_done = saw_tool_calls = skip_next_blank = stalled = False
            while True:
                try:
                    chunk = resp.read1(65536)
                except TimeoutError:
                    if body.get("stream"):
                        status, stalled = self._emit_stall_error(body.get("model"), is_anth_stream=is_anth_stream), True
                        break
                    raise
                if not chunk:
                    break
                if body.get("stream") and not got_output:
                    got_output = True
                    self._set_idle_timeout(conn)
                if is_oai_stream:
                    sse_buf += chunk
                    out_buf = bytearray()
                    while b"\n" in sse_buf:
                        raw_line, sse_buf = sse_buf.split(b"\n", 1)
                        sline = raw_line.strip()
                        if not sline:
                            if photo_rw is None:
                                if skip_next_blank:
                                    skip_next_blank = False
                                else:
                                    out_buf.extend(raw_line + b"\n")
                            continue
                        if sline == b"data: [DONE]":
                            saw_done, skip_next_blank = True, True
                            continue
                        skip_next_blank = False
                        if not sline.startswith(b"data: "):
                            out_buf.extend((sline + b"\n") if photo_rw is not None else (raw_line + b"\n"))
                            continue
                        try:
                            sev = json.loads(sline[6:])
                        except ValueError:
                            out_buf.extend((sline + b"\n\n") if photo_rw is not None else (raw_line + b"\n"))
                            continue
                        drop_empty_delta = False
                        for ch in sev.get("choices") or []:
                            dl = ch.get("delta") or {}
                            if dl.get("tool_calls"):
                                saw_tool_calls = True
                            c_piece = dl.get("content") or ""
                            if c_piece:
                                out_chars += len(c_piece)
                                if photo_rw is not None:
                                    new_piece = photo_rw.feed(c_piece)
                                    dl["content"] = new_piece
                                    if new_piece:
                                        out_text_parts.append(new_piece)
                                    elif not dl.get("role") and not dl.get("reasoning_content") and not dl.get("tool_calls") and not ch.get("finish_reason"):
                                        drop_empty_delta = True
                                else:
                                    out_text_parts.append(c_piece)
                            r_piece = dl.get("reasoning_content") or ""
                            if r_piece:
                                out_chars += len(r_piece)
                            if (c_piece or r_piece or dl.get("tool_calls")) and first_token_at is None:
                                first_token_at = time.time()
                                self._clear_owui_loading_status(entry, ui_meta)
                            if photo_rw is not None and ch.get("finish_reason"):
                                tail_piece = photo_rw.flush()
                                if tail_piece:
                                    out_text_parts.append(tail_piece)
                                    out_buf.extend(
                                        b"data: " + json.dumps({
                                            "id": sev.get("id") or "chatcmpl-tail",
                                            "object": "chat.completion.chunk",
                                            "created": sev.get("created") or int(time.time()),
                                            "model": sev.get("model") or model,
                                            "choices": [{"index": 0, "delta": {"content": tail_piece}, "finish_reason": None}],
                                        }, ensure_ascii=False).encode("utf-8") + b"\n\n"
                                    )
                        su = sev.get("usage") or {}
                        if su:
                            in_tokens = int(su.get("prompt_tokens") or su.get("input_tokens") or in_tokens)
                            out_tokens = int(su.get("completion_tokens") or su.get("output_tokens") or out_tokens)
                        if photo_rw is not None:
                            if not drop_empty_delta:
                                out_buf.extend(b"data: " + json.dumps(sev, ensure_ascii=False).encode("utf-8") + b"\n\n")
                        else:
                            out_buf.extend(raw_line + b"\n")
                    chunk = bytes(out_buf)
                elif is_anth_stream:
                    sse_buf += chunk
                    while b"\n" in sse_buf:
                        sline, sse_buf = sse_buf.split(b"\n", 1)
                        sline = sline.strip()
                        if not sline.startswith(b"data: "):
                            continue
                        try:
                            sev = json.loads(sline[6:])
                        except ValueError:
                            continue
                        etype = sev.get("type")
                        if etype == "message_start":
                            in_tokens = token_ledger.usage_counts((sev.get("message") or {}).get("usage"))[0] or in_tokens
                        elif etype == "content_block_delta" and first_token_at is None:
                            first_token_at = time.time()
                        elif etype == "message_delta":
                            mi, mo = token_ledger.usage_counts(sev.get("usage"))
                            in_tokens, out_tokens = mi or in_tokens, mo or out_tokens
                elif body_copy is not None and len(body_copy) < 16_000_000:
                    body_copy += chunk
                if chunk:
                    self._chunk(chunk)

            gen_ended = time.time()
            if is_oai_stream and not stalled:
                rem_line = sse_buf.strip()
                if rem_line == b"data: [DONE]":
                    saw_done = True
                elif rem_line:
                    self._chunk(sse_buf + b"\n\n")
                emit_post, _, _ = self._make_oai_emitter(model, tier=entry.get("tier", ""))
                self._finalize_oai_stream(
                    body, model, entry, ui_meta, "".join(out_text_parts),
                    photo_rw=photo_rw, saw_tool_calls=saw_tool_calls,
                    emit_delta=lambda s: emit_post({"content": s}),
                )
                self._emit_usage(
                    model, in_tokens, out_tokens, out_chars, body, started, first_token_at, entry,
                    ended=gen_ended, emit=emit_post,
                )
                wait_done.set()
                self._end_sse(send_done=saw_done)
            elif is_oai_stream and stalled:
                wait_done.set()
                self._end_sse(send_done=True)
            else:
                if is_anth_stream and (in_tokens or out_tokens):
                    _build_usage_stats(in_tokens, out_tokens, started, first_token_at, entry, ended=gen_ended)
                elif body_copy:
                    try:
                        bi, bo = token_ledger.usage_counts(json.loads(bytes(body_copy)).get("usage"))
                        if bi:
                            entry["input_tokens"] = bi
                        if bo:
                            entry["output_tokens"] = bo
                    except (ValueError, AttributeError):
                        pass
                wait_done.set()
                self._end_sse(send_done=False)
        except Exception as e:
            status = self._handle_stream_exception(e, door_err, status, client_aborted)
        finally:
            if wait_done is not None:
                wait_done.set()
            if conn is not None:
                conn.close()
        self._finish_accounting(entry, body, payload, started, status, in_tokens=in_tokens, out_tokens=out_tokens, out_chars=out_chars)

    # -- OpenAI request answered via LM Studio's Anthropic endpoint, so the thinking cap (+ tools) applies
    def _forward_translated(self, body, model, budget, entry):
        started = time.time()
        abody = openai_to_anthropic(body, model, budget)
        payload = json.dumps(abody).encode()
        stream = abody["stream"]
        max_parallel_tools = MAX_PARALLEL_TOOL_CALLS_OWUI if entry.get("_owui_stream") else MAX_PARALLEL_TOOL_CALLS_AGENT
        hdr = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        hdrs = {"X-Router-Tier": entry["tier"], "X-Router-Model": model}
        status, conn, wait_done, client_aborted = "?", None, None, [False]
        in_tokens, thought_len, answer, tool_arg_chars = 0, 0, [], 0
        try:
            conn, resp, status, wait_done, client_aborted = self._open_upstream(
                "/v1/messages", payload, hdr, model, "openai", entry
            )
            if resp is None:
                self._record(entry, abody, payload, started, status)
                return
            if not stream:
                raw = resp.read()
                wait_done.set()
                tdata = json.loads(raw)
                ti, to = token_ledger.usage_counts(tdata.get("usage"))
                if ti:
                    entry["input_tokens"] = ti
                if to:
                    entry["output_tokens"] = to
                oai_obj = anthropic_to_openai(tdata, model, max_tool_calls=max_parallel_tools)
                msg_obj = oai_obj["choices"][0]["message"]
                if not msg_obj.get("tool_calls") and msg_obj.get("content"):
                    foot = self._html_footer_with_repair(body, msg_obj["content"], model, entry)
                    if foot:
                        msg_obj["content"] += foot
                self._json(200, oai_obj, hdrs)
                self._record(entry, abody, payload, started, status)
                return

            self._ensure_sse_headers(tier=entry["tier"], model=model, extra_headers=hdrs)
            ui_meta = self._emit_owui_preamble(entry)
            emit, _, _ = self._make_oai_emitter(model, tier=entry["tier"])
            emit({"role": "assistant", "content": ""})
            notice = entry.pop("_notice", None)
            if notice:
                emit({"content": notice})

            buf, got_output, first_token_at, out_tokens = b"", False, None, 0
            footer_done = looped = tool_looped = saw_tool_use = False
            photo_rw_t = (
                rich_ui.PhotoStreamRewriter(ui_meta.get("verified_images"))
                if entry.get("_owui_stream") and ui_meta.get("verified_images")
                else None
            )
            thought, thought_tail, checked_at = [], "", 0
            cur_tool_idx, pending_tools, seen_tool_sigs, dup_tool_calls = -1, OrderedDict(), set(), 0

            def _finalize_tool_block(blk):
                nonlocal cur_tool_idx, dup_tool_calls, tool_looped, saw_tool_use, tool_arg_chars
                raw_parts = "".join(blk["parts"]).strip()
                if raw_parts:
                    raw_args = raw_parts
                elif isinstance(blk.get("init"), dict) and blk["init"]:
                    raw_args = json.dumps(blk["init"], ensure_ascii=False)
                else:
                    raw_args = "{}"
                tool_arg_chars += len(raw_args)
                sig = _canonical_tool_sig(blk["name"], raw_args)
                if sig in seen_tool_sigs:
                    dup_tool_calls += 1
                    if dup_tool_calls >= 2 or (saw_tool_use and len(seen_tool_sigs) >= 3):
                        tool_looped = True
                    return
                if len(seen_tool_sigs) >= max_parallel_tools:
                    tool_looped = True
                    return
                seen_tool_sigs.add(sig)
                cur_tool_idx += 1
                saw_tool_use = True
                emit({
                    "tool_calls": [{
                        "index": cur_tool_idx,
                        "id": blk["id"],
                        "type": "function",
                        "function": {"name": blk["name"], "arguments": raw_args},
                    }]
                })

            while True:
                try:
                    chunk = resp.read1(65536)
                except TimeoutError:
                    status = self._emit_stall_error(model)
                    break
                if not chunk:
                    break
                if not got_output:
                    got_output = True
                    self._set_idle_timeout(conn)
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.startswith(b"data: "):
                        continue
                    try:
                        ev = json.loads(line[6:])
                    except ValueError:
                        continue
                    etype = ev.get("type")
                    if etype == "message_start":
                        u = ((ev.get("message") or {}).get("usage") or {})
                        in_tokens = int(u.get("input_tokens") or in_tokens)
                    elif etype == "content_block_start":
                        cb = ev.get("content_block") or {}
                        if cb.get("type") == "tool_use":
                            if first_token_at is None:
                                first_token_at = time.time()
                                self._clear_owui_loading_status(entry, ui_meta)
                            pending_tools[ev.get("index")] = {
                                "id": cb.get("id") or ("call_" + uuid.uuid4().hex[:12]),
                                "name": cb.get("name") or "",
                                "init": cb.get("input"),
                                "parts": [],
                            }
                    elif etype == "content_block_delta":
                        if first_token_at is None:
                            first_token_at = time.time()
                            self._clear_owui_loading_status(entry, ui_meta)
                        dl = ev.get("delta", {})
                        dtype = dl.get("type")
                        if dtype == "text_delta":
                            raw_t = dl.get("text", "")
                            out_t = photo_rw_t.feed(raw_t) if photo_rw_t is not None else raw_t
                            if out_t:
                                answer.append(out_t)
                                emit({"content": out_t})
                        elif dtype == "thinking_delta":
                            piece = dl.get("thinking", "")
                            emit({"reasoning_content": piece})
                            thought.append(piece)
                            thought_len += len(piece)
                            thought_tail = (thought_tail + piece)[-16000:]
                            if thought_len - checked_at >= LOOP_CHECK_EVERY:
                                checked_at = thought_len
                                if thinking_loops(thought_tail):
                                    looped = True
                                    break
                        elif dtype == "input_json_delta":
                            pjson = dl.get("partial_json") or ""
                            if pjson:
                                bidx = ev.get("index")
                                if bidx in pending_tools:
                                    pending_tools[bidx]["parts"].append(pjson)
                                elif pending_tools:
                                    pending_tools[next(reversed(pending_tools))]["parts"].append(pjson)
                    elif etype == "content_block_stop":
                        blk = pending_tools.pop(ev.get("index"), None)
                        if blk is not None:
                            _finalize_tool_block(blk)
                            if tool_looped:
                                break
                    elif etype == "message_delta":
                        gen_ended = time.time()
                        if pending_tools:
                            for blk in list(pending_tools.values()):
                                _finalize_tool_block(blk)
                                if tool_looped:
                                    break
                            pending_tools.clear()
                            if tool_looped:
                                break
                        u = ev.get("usage") or {}
                        out_tokens = int(u.get("output_tokens") or out_tokens)
                        stop_reason = (ev.get("delta") or {}).get("stop_reason")
                        if photo_rw_t is not None:
                            rem_t = photo_rw_t.flush()
                            if rem_t:
                                answer.append(rem_t)
                                emit({"content": rem_t})
                        self._clear_owui_loading_status(entry, ui_meta)
                        if not answer and not saw_tool_use and not looped and thought:
                            recovered = "".join(thought).strip()
                            if recovered:
                                answer.append(recovered)
                                emit({"content": recovered})
                                entry["recovered_from_thinking"] = True
                        full_ans = "".join(answer)
                        if not footer_done:
                            footer_done = True
                            self._finalize_oai_stream(
                                body, model, entry, ui_meta, full_ans,
                                photo_rw=None, saw_tool_calls=saw_tool_use,
                                emit_delta=lambda s: emit({"content": s}),
                            )
                        written_chars = thought_len + sum(len(a) for a in answer) + tool_arg_chars
                        fin = "tool_calls" if (saw_tool_use or stop_reason == "tool_use") else FINISH.get(stop_reason, "stop")
                        self._emit_usage(
                            model, in_tokens, out_tokens, written_chars, body, started, first_token_at, entry,
                            ended=gen_ended, emit=emit, finish=fin,
                        )
                if tool_looped:
                    northcua_harness._close_http_conn(conn)
                    log(f"TOOL_LOOP: {model} hit duplicate/excessive parallel tool calls ({len(seen_tool_sigs)} kept, "
                        f"{dup_tool_calls} duplicates dropped), cutting stream cleanly")
                    status = 200
                    entry["tool_loop_cut"] = f"{len(seen_tool_sigs)} kept, {dup_tool_calls} dup dropped"
                    self._clear_owui_loading_status(entry, ui_meta)
                    written_chars = thought_len + sum(len(a) for a in answer) + tool_arg_chars
                    self._emit_usage(
                        model, in_tokens, out_tokens, written_chars, body, started, first_token_at, entry,
                        emit=emit, finish=("tool_calls" if saw_tool_use else "stop"),
                    )
                    break
                if looped:
                    log(f"LOOP: {model} repeated the same reasoning {LOOP_REPEATS} times after "
                        f"{thought_len} characters of thinking, request stopped")
                    status = "stopped (thinking loop)"
                    self._clear_owui_loading_status(entry, ui_meta)
                    written_chars = thought_len + sum(len(a) for a in answer) + tool_arg_chars
                    usage_stats = self._emit_usage(
                        model, in_tokens, out_tokens, written_chars, body, started, first_token_at, entry, finish="stop",
                    )
                    emit({"content": LOOP_STOPPED_NOTICE}, "stop", usage=usage_stats)
                    break
            wait_done.set()
            self._end_sse(send_done=True)
        except Exception as e:
            status = self._handle_stream_exception(e, "openai", status, client_aborted)
        finally:
            if wait_done is not None:
                wait_done.set()
            if conn is not None:
                conn.close()
        written_total = thought_len + sum(len(a) for a in answer) + tool_arg_chars
        self._finish_accounting(entry, abody, payload, started, status, in_tokens=in_tokens, out_chars=written_total)

    # -- unified NorthCUA runner (Playwright MCP browser loop / Official Harness / Windows Desktop)
    def _run_cua_chat_task(self, body, model, entry, *, label, runner, extract_meta):
        started = time.time()
        payload = json.dumps(body).encode() if SAVE_LAST_REQUEST else None
        stream = bool(body.get("stream"))
        hdrs = {"X-Router-Tier": entry["tier"], "X-Router-Model": model}
        should_stop = lambda: _socket_disconnected(self.connection)
        status = 200
        try:
            if not stream:
                res = runner(on_progress=None, should_stop=should_stop)
                extract_meta(res)
                if res.get("terminal_status") == "cancelled":
                    self.close_connection = True
                    status = "200 (client disconnected)"
                    self._record(entry, body, payload, started, status)
                    return
                self._json(200, {
                    "id": "chatcmpl-" + uuid.uuid4().hex[:24],
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": res["answer"]}}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }, hdrs)
                self._record(entry, body, payload, started, status)
                return

            self._ensure_sse_headers(tier=entry["tier"], model=model, extra_headers=hdrs)
            ui_meta = self._emit_owui_preamble(entry)
            emit, _, _ = self._make_oai_emitter(model, tier=entry["tier"])
            emit({"role": "assistant", "content": ""})

            def _on_progress(txt):
                self._clear_owui_loading_status(entry, ui_meta)
                emit({"reasoning_content": txt})

            res = runner(on_progress=_on_progress, should_stop=should_stop)
            extract_meta(res)
            self._clear_owui_loading_status(entry, ui_meta)
            if res.get("terminal_status") == "cancelled":
                self.close_connection = True
                status = "200 (client disconnected)"
            else:
                emit({"content": res["answer"]})
                emit({}, "stop")
                self._end_sse(send_done=True)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            status = "200 (client disconnected)"
        except Exception as e:
            self.close_connection = True
            status = f"failed: {e.__class__.__name__}: {e}"
            try:
                self._error(502, "openai", f"{label} failed: {e}")
            except Exception:
                pass
        self._record(entry, body, payload, started, status)

    def _forward_harness(self, body, model, headed, entry):
        query = northcua_harness.build_query_from_messages(body.get("messages") or [])
        entry["harness"] = "headed" if headed else "headless"
        self._run_cua_chat_task(
            body, model, entry,
            label="NorthCUA Harness",
            runner=lambda on_progress, should_stop: northcua_harness.run_web_task(
                query, headed=headed, on_progress=on_progress, should_stop=should_stop,
            ),
            extract_meta=lambda res: entry.update(
                harness_steps=res["steps"], harness_status=res["status"], start_url=res["url"]
            ),
        )

    def _forward_desktop(self, body, model, entry):
        query = northcua_harness.build_query_from_messages(body.get("messages") or [])
        entry["desktop"] = "native"
        self._run_cua_chat_task(
            body, model, entry,
            label="NorthCUA Desktop",
            runner=lambda on_progress, should_stop: northcua_harness.run_desktop_task(
                query, on_progress=on_progress, should_stop=should_stop,
            ),
            extract_meta=lambda res: entry.update(desktop_steps=res["steps"], desktop_status=res["status"]),
        )

    def _forward_browser_mcp(self, body, model, headed, entry):
        msgs = body.get("messages") or []
        entry["browser_mcp"] = "headed" if headed else "headless"
        entry["brief"] = "browser agent"
        sys_prompt = BROWSER_AGENT_SYSTEM.format(today=web_search.today_text())

        def _meta(res):
            entry.update(browser_steps=res["steps"], model_calls=res["model_calls"], browser_status=res["status"])
            if res.get("pages_shrunk_kb"):
                entry["pages_shrunk_kb"] = res["pages_shrunk_kb"]
            if res.get("url"):
                entry["last_url"] = res["url"]

        self._run_cua_chat_task(
            body, model, entry,
            label="Browser MCP loop",
            runner=lambda on_progress, should_stop: northcua_harness.run_playwright_task(
                msgs, model=model, system_prompt=sys_prompt, headed=headed,
                on_progress=on_progress, should_stop=should_stop,
                lmstudio_host=LMSTUDIO_HOST, lmstudio_port=LMSTUDIO_PORT,
                page_shrink_fn=page_text.shrink, page_limit_last=PAGE_LIMIT_LAST, page_limit_older=PAGE_LIMIT_OLDER,
            ),
            extract_meta=_meta,
        )

    # -- HTML check & auto-repair delegates
    @staticmethod
    def _auto_repair_html_once(model, path, html, res):
        return html_files.auto_repair_html_once(
            html, res, model,
            path=path,
            lmstudio_host=LMSTUDIO_HOST,
            lmstudio_port=LMSTUDIO_PORT,
            think_budget=HTML_REPAIR_THINK_BUDGET,
            log_fn=log,
            count_internal_fn=count_internal,
        )

    @classmethod
    def _html_footer_with_repair(cls, body, text, model, entry, emit_fn=None, status_fn=None):
        return html_files.html_footer_with_repair(
            text, body, model,
            entry=entry,
            is_internal_fn=is_internal_call,
            has_external_tools_fn=has_external_tools,
            repair_models=(MODELS["code"], MODELS["deep"]),
            emit_fn=emit_fn,
            status_fn=status_fn,
            repair_fn=lambda h, r, m, path=None: cls._auto_repair_html_once(m, path, h, r),
            log_fn=log,
        )

    def _record(self, entry, body, payload, started, status):
        for k in ("_notice", "_ui", "_owui_stream", "_owui_selected_model", "_owui_loading_status"):
            entry.pop(k, None)
        if SAVE_LAST_REQUEST and payload is not None:
            try:
                LOG_FILE.with_name(f"last_request_{entry.get('tier', 'x')}.json").write_bytes(payload)
            except OSError:
                pass
        entry.update(
            time=time.strftime("%H:%M:%S"),
            stream=bool(body.get("stream")),
            status=status,
            seconds=round(time.time() - started, 1),
        )
        if payload is not None:
            entry["request_kb"] = len(payload) // 1024
        with _lock:
            _recent.append(entry)
        if entry.get("swap"):
            _invalidate_model_state()
        log(json.dumps(entry))
        if entry.get("input_tokens") or entry.get("output_tokens"):
            ua = self.headers.get("User-Agent", "") if self.headers else ""
            token_ledger.record(
                "request", token_ledger.client_name(ua, entry.get("asked")), entry.get("tier"),
                entry.get("model", body.get("model")), entry.get("input_tokens", 0), entry.get("output_tokens", 0),
                door="anthropic" if str(self.path).startswith("/v1/messages") else "openai",
                estimated=entry.get("tokens_estimated", False), tok_s=entry.get("tok_s", ""),
                seconds=entry.get("seconds", ""), status=status, user_agent=ua,
            )


def router_already_running():
    try:
        conn = http.client.HTTPConnection(LISTEN_HOST, LISTEN_PORT, timeout=3)
        conn.request("GET", "/health")
        ok = conn.getresponse().status == 200
        conn.close()
        return ok
    except OSError:
        return False


def main():
    if router_already_running():
        log("router: another router already answers on :4000, this copy exits")
        return
    try:
        server = ExclusiveServer((LISTEN_HOST, LISTEN_PORT), Handler)
    except OSError as e:
        log(f"router: cannot take :4000 ({e}), this copy exits")
        return
    server.daemon_threads = True
    log(f"router v3 listening on http://{LISTEN_HOST}:{LISTEN_PORT} -> LM Studio {LMSTUDIO_HOST}:{LMSTUDIO_PORT}")
    try:
        html_files.start_server()
        log(f"generated apps served on http://{html_files.FILES_HOST}:{html_files.FILES_PORT} "
            f"(folder {html_files.GENERATED_DIR})")
    except OSError as e:
        log(f"generated-apps file server not started: {e}")
    try:
        northcua_harness.start_server()
        log(f"NorthCUA Harness MCP server listening on http://{northcua_harness.MCP_HOST}:{northcua_harness.MCP_PORT}/mcp")
    except OSError as e:
        log(f"NorthCUA Harness MCP server not started: {e}")
    threading.Thread(target=ensure_cpu_models, args=("startup",), daemon=True).start()
    threading.Thread(target=_keeper_loop, daemon=True, name="cpu-keeper").start()
    server.serve_forever()


if __name__ == "__main__":
    main()
