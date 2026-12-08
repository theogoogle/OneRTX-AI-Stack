"""Voice-cloning podcast narration client for the router (talks to 127.0.0.1:8945)."""
import http.client
import json
import re
import socket
import threading

VOICE_HOST, VOICE_PORT = "127.0.0.1", 8945
VOICE_VRAM_MB = 9000   # unload LM Studio GPU models if free VRAM is below 9 GB

VOICE_EXCLUDE_RE = re.compile(
    r"^\s*(?:what|how|why|which|where|when|explain|describe|compare(?!.*:)|list|recommend|"
    r"comment|pourquoi|quel(?:le)?s?|explique|d[ée]cris)\b"
    r"|```|\b(?:python|javascript|typescript|html|css|script|code|coding|app|website|api|server|function|program)\b",
    re.I,
)
VOICE_CHAT_RE = re.compile(
    r"(?:"
    r"\b(?:read|narrate|speak|tell|voice|say|recite|record|convert|turn|generate|make|"
    r"lis|raconte|narre|dis|r[ée]cite|enregistre|convertis|transforme|fais|g[ée]n[èe]re|cr[ée]e)\b"
    r"[^.!?\n]{0,110}?"
    r"\b(?:(?:in|with|using)\s+my\s+(?:cloned?\s+)?voice|(?:with\s+)?my\s+(?:cloned?\s+)?voice|"
    r"(?:avec|dans)\s+ma\s+voix(?:\s+clon[ée]e)?|voix\s+clon[ée]e)\b"
    r"|^\s*(?:can|could|would|will|peux[- ]tu|pourrais[- ]tu|pouvez[- ]vous)?[^\n]{0,140}?"
    r"\b(?:read|narrate|lis|raconte|narre|podcast|audiobook|qwen3?-tts|chatterbox)\b[^\n]{0,140}:"
    r"|^\s*(?:compare|test|try|essaie|teste)\b[^\n]{0,120}\b(?:qwen3?|chatterbox)\b[^\n]{0,120}:"
    r")",
    re.I,
)
_VOICE_EXCL_RE = VOICE_EXCLUDE_RE
_VOICE_DIRECT_RE = VOICE_CHAT_RE

_REMINDER_BLOCKS_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S | re.I)
_OPENWEBUI_TASK_RE = re.compile(r"^\s*###\s*Task:(?!\s*Respond to the user query)", re.I)
_RAG_TEMPLATE_RE = re.compile(r"^\s*###\s*Task:\s*Respond to the user query", re.I)
_CODE_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)(?:```|\Z)", re.S)

_OWUI_BUILTIN_MARK = frozenset(("get_current_timestamp", "calculate_timestamp"))
_AGENT_TOOL_NAMES = frozenset((
    "bash", "shell", "terminal", "exec_command", "run_shell_command", "run_command", "execute",
    "edit", "edit_file", "write", "write_file", "create_file", "replace_file_content",
    "str_replace_editor", "str_replace_based_edit_tool", "apply_patch", "multiedit",
    "glob", "grep", "read", "list", "webfetch", "todowrite", "todoread", "patch", "ls", "find",
))


def _user_text(content) -> str:
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"]
    return _REMINDER_BLOCKS_RE.sub("", "\n".join(parts)).strip()


def _has_coding_agent_tools(body: dict) -> bool:
    names = set()
    for t in body.get("tools") or []:
        if isinstance(t, dict):
            n = (t.get("function") or {}).get("name") or t.get("name") or ""
            if n:
                names.add(n)
    if not names or _OWUI_BUILTIN_MARK <= names:
        return False
    return bool({n.lower() for n in names} & _AGENT_TOOL_NAMES)


def is_voice_narration_request(text: str) -> bool:
    """True when the prompt explicitly asks to narrate/read pasted story text in the user's cloned voice."""
    if not text:
        return False
    head = text.strip()[:300]
    if not head or VOICE_EXCLUDE_RE.search(head):
        return False
    return bool(VOICE_CHAT_RE.search(head))


def is_voice_chat_request(body, door: str = "openai", *, user_text_fn=None, is_coding_agent_fn=None):
    """(True, reason) when a chat completion should be narrated by Podcast Voice Studio (never triggers on housekeeping)."""
    if door != "openai" or not isinstance(body, dict):
        return False, ""
    extract_text = user_text_fn or _user_text
    check_agent = is_coding_agent_fn or _has_coding_agent_tools
    model = str(body.get("model") or "").lower()
    bare = model[6:] if model.startswith("local-") else model
    msgs = body.get("messages") or []
    last = next((m for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"), None)
    last_text = extract_text(last.get("content")) if last else ""
    if last and _OPENWEBUI_TASK_RE.match(last_text):
        return False, ""
    if bare in ("voice", "podcast"):
        return True, "forced by model name"
    if bare == "auto" and last_text and not check_agent(body) and not _RAG_TEMPLATE_RE.match(last_text):
        if is_voice_narration_request(last_text):
            return True, "voice narration request -> Podcast Voice Studio"
    return False, ""


def resolve_story_input(messages, *, user_text_fn=None) -> str:
    """Use pasted story text directly, or pull the prior assistant story when the user gives a short command."""
    msgs = messages or []
    extract_text = user_text_fn or _user_text
    last_idx = next(
        (i for i in range(len(msgs) - 1, -1, -1) if isinstance(msgs[i], dict) and msgs[i].get("role") == "user"),
        None,
    )
    if last_idx is None:
        return ""
    txt = extract_text(msgs[last_idx].get("content"))
    # If the user only gave a short directive ("Read that story in my voice") without pasting the story,
    # pull the most recent prose assistant reply in this conversation.
    has_colon_body = ":" in txt[:200] and len(txt.split(":", 1)[1].split()) >= 6
    if not has_colon_body and len(txt.split()) <= 18:
        for m in reversed(msgs[:last_idx]):
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            prev = extract_text(m.get("content"))
            if prev and not prev.lstrip().startswith("### 🎙️") and not _CODE_FENCE_RE.search(prev) and len(prev.split()) >= 15:
                return txt.rstrip(":") + ":\n\n" + prev
    return txt


def _request(method: str, path: str, body=None, timeout: float = 15.0):
    """Send a short-lived HTTP request to voice-tts -> (status, headers, raw_bytes)."""
    conn = http.client.HTTPConnection(VOICE_HOST, VOICE_PORT, timeout=timeout)
    try:
        if body is None:
            conn.request(method, path)
        else:
            payload = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, payload, {"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, resp.headers, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _abort_conn(conn, resp=None, *, close_handles: bool = False):
    """Force-close underlying socket(s) so blocking getresponse()/readline() unblocks immediately on Windows."""
    socks = []
    for obj, attr in ((conn, "sock"), (getattr(getattr(resp, "fp", None), "raw", None), "_sock")):
        s = getattr(obj, attr, None)
        if s is not None and s not in socks:
            socks.append(s)
    for sock in socks:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        # HTTPResponse.fp holds an _io_refs reference on the socket, so sock.close() alone defers
        # closesocket() on Windows and leaves resp.readline() blocked until the server sends data.
        real_close = getattr(sock, "_real_close", None)
        if callable(real_close):
            try:
                real_close()
            except Exception:
                pass
    if close_handles or not socks:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def health(timeout: float = 2.0):
    try:
        status_code, _headers, raw = _request("GET", "/health", timeout=timeout)
        return json.loads(raw) if status_code == 200 else None
    except Exception:
        return None


def available() -> bool:
    return health() is not None


def status():
    """Return (active_engine_or_None, busy_bool)."""
    h = health()
    if not h:
        return None, False
    eng = h.get("active_engine")
    return eng, bool(eng)


def unload(timeout: float = 15.0) -> bool:
    try:
        status_code, _headers, _raw = _request("POST", "/unload", body={}, timeout=timeout)
        return status_code == 200
    except Exception:
        return False


def narrate_stream(body: dict, on_progress=None, should_stop=None, timeout: int = 3600) -> dict:
    """Call POST /narrate and stream NDJSON progress until result."""
    conn = http.client.HTTPConnection(VOICE_HOST, VOICE_PORT, timeout=timeout)
    resp_ref = [None]
    done = threading.Event()
    cancelled = threading.Event()
    cancel_lock = threading.Lock()

    def _trigger_cancel():
        with cancel_lock:
            if cancelled.is_set():
                return
            cancelled.set()
        _abort_conn(conn, resp_ref[0])
        threading.Thread(target=unload, daemon=True, name="voice-cancel-unload").start()

    def _watch_stop():
        while not done.wait(0.25):
            try:
                if should_stop():
                    _trigger_cancel()
                    break
            except Exception:
                pass

    try:
        if should_stop:
            if should_stop():
                _trigger_cancel()
                raise RuntimeError("cancelled by client")
            threading.Thread(target=_watch_stop, daemon=True, name="voice-disconnect-watch").start()

        conn.request("POST", "/narrate", json.dumps(body, ensure_ascii=False).encode("utf-8"),
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp_ref[0] = resp
        if resp.status != 200:
            raise RuntimeError(f"voice-tts returned HTTP {resp.status}: {resp.read().decode('utf-8', 'replace')[:300]}")
        while True:
            if cancelled.is_set() or (should_stop and should_stop()):
                _trigger_cancel()
                raise RuntimeError("cancelled by client")
            chunk = resp.readline()
            if not chunk:
                if cancelled.is_set():
                    raise RuntimeError("cancelled by client")
                break
            line = chunk.decode("utf-8", "replace").strip()
            if not line:
                continue
            ev = json.loads(line)
            kind = ev.get("type")
            if kind == "progress":
                if on_progress:
                    on_progress(ev.get("message", ""))
            elif kind == "result":
                return ev
            elif kind == "error":
                raise RuntimeError(ev.get("error") or "voice narration failed")
        if cancelled.is_set():
            raise RuntimeError("cancelled by client")
        raise RuntimeError("voice-tts stream ended without a result")
    except Exception:
        if cancelled.is_set():
            raise RuntimeError("cancelled by client")
        raise
    finally:
        done.set()
        if cancelled.is_set():
            _abort_conn(conn, resp_ref[0], close_handles=True)
        else:
            try:
                conn.close()
            except Exception:
                pass


def speech_bytes(body: dict, timeout: int = 300):
    """Proxy OpenAI-format POST /v1/audio/speech -> (status, content_type, raw_bytes)."""
    status_code, headers, data = _request("POST", "/v1/audio/speech", body=body, timeout=timeout)
    ctype = headers.get("Content-Type") or "audio/mpeg"
    return status_code, ctype, data


def format_narration_markdown(res: dict) -> str:
    """Format an inline Open WebUI audio player + MP3 download reply (plus A/B player link when comparing)."""
    lang_label = "French (FR)" if res.get("language") == "fr" else "English (EN)"
    tracks = res.get("tracks") or []
    lines = [
        f"### 🎙️ {res.get('title', 'Podcast Story')}",
        f"**Language:** {lang_label} · **Voice:** `{res.get('voice', 'default')}` · "
        f"**Length:** {res.get('word_count', 0)} words ({res.get('chunk_count', 0)} segments)",
        "",
    ]
    if len(tracks) > 1 and res.get("player_url"):
        lines.append(f"🎧 **[Open Podcast Player & A/B Compare]({res['player_url']})** *(works on PC & phone)*")
        lines.append("")
    for tr in tracks:
        url = tr.get("url", "")
        dl_sep = "&" if "?" in url else "?"
        dl_url = f"{url}{dl_sep}download=1" if url else ""
        lines.append(
            f"**{tr['label']}** ({tr['duration_str']} audio, generated in {tr['elapsed_str']}) · "
            f"[Download {tr['filename']}]({dl_url})"
        )
        if url:
            lines.append("")
            lines.append(f"<div><audio>{url}</audio></div>")
            lines.append("")
    if not res.get("has_transcript"):
        lines.append(
            "> ℹ️ *Tip: adding a `.txt` transcript next to your reference voice clip in "
            "`%USERPROFILE%\\AI\\voice-tts\\voices` (or in http://127.0.0.1:8945) improves Qwen3-TTS voice similarity.*"
        )
    return "\n".join(lines).rstrip()
