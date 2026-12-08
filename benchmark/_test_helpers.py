"""Shared offline test helpers for router unit tests (pure stdlib, python -I safe)."""
import io
import json
import socket
import sys
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = BENCH_DIR.parent / "scripts"
AI_ROOT = BENCH_DIR.parent.parent / "AI"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def clear_router_caches(router):
    """Clear all router LRU/TTL caches safely (including Wave-5-optional legacy caches)."""
    for name in (
        "_conversation_tier",
        "_label_cache",
        "_coding_route_cache",
        "_semantic_route_cache",
        "_unified_route_cache",
        "_web_cache",
        "_owui_db_tools_cache",
    ):
        cache = getattr(router, name, None)
        if hasattr(cache, "clear"):
            cache.clear()
    probe = getattr(router, "_sidecar_probe_cache", None)
    if isinstance(probe, dict):
        probe.update(comfy_at=0.0, voice_at=0.0)
    mstate = getattr(router, "_model_state", None)
    if isinstance(mstate, dict):
        mstate["at"] = 0.0
        mstate["models"] = {}
    unhealthy = getattr(router, "_unified_unhealthy", None)
    if isinstance(unhealthy, list) and len(unhealthy) >= 2:
        unhealthy[0], unhealthy[1] = 0.0, ""


class FakeSock:
    """Minimal socket stand-in recording timeout changes."""

    def __init__(self):
        self.timeouts = []

    def settimeout(self, timeout):
        self.timeouts.append(timeout)


class FakeSSEResp:
    """Offline HTTPResponse stand-in supporting raw payloads or exact chunk lists."""

    def __init__(self, raw=b"", status=200, headers=None, chunks=None):
        self.status = status
        self._headers = dict(headers) if headers is not None else {"Content-Type": "text/event-stream"}
        if chunks is not None:
            self._chunks = [c.encode("utf-8") if isinstance(c, str) else c for c in chunks]
            self._bio = None
        else:
            data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
            self._chunks = None
            self._bio = io.BytesIO(data)

    def getheader(self, name, default=None):
        low = name.lower()
        for k, v in self._headers.items():
            if k.lower() == low:
                return v
        return default

    def getheaders(self):
        return list(self._headers.items())

    def read1(self, n=65536):
        if self._chunks is not None:
            if not self._chunks:
                return b""
            nxt = self._chunks.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        return self._bio.read(n)

    def read(self, n=-1):
        if self._chunks is not None:
            out = bytearray()
            while self._chunks:
                nxt = self._chunks.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                out.extend(nxt)
            return bytes(out)
        return self._bio.read() if n is None or n < 0 else self._bio.read(n)


class FakeHTTPConn:
    """Offline http.client.HTTPConnection stand-in."""

    def __init__(self, resp_or_raw=b"", status=200, headers=None, chunks=None):
        self.sock = FakeSock()
        self.requests = []
        self.closed = False
        if isinstance(resp_or_raw, FakeSSEResp):
            self._resp = resp_or_raw
        else:
            self._resp = FakeSSEResp(resp_or_raw, status=status, headers=headers, chunks=chunks)

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, dict(headers or {})))

    def getresponse(self):
        return self._resp

    def close(self):
        self.closed = True


class CaptureWriter:
    """In-memory wfile stand-in with HTTP chunked decoding and SSE helpers."""

    def __init__(self):
        self._buf = io.BytesIO()

    def write(self, data):
        return self._buf.write(data)

    def flush(self):
        pass

    def getvalue(self):
        return self._buf.getvalue()

    def dechunked(self):
        raw = self._buf.getvalue()
        out, i, n = bytearray(), 0, len(raw)
        while i < n:
            crlf = raw.find(b"\r\n", i)
            if crlf < 0:
                return raw
            try:
                size = int(raw[i:crlf].split(b";", 1)[0], 16)
            except ValueError:
                return raw
            i = crlf + 2
            if size == 0:
                break
            out.extend(raw[i:i + size])
            i += size + 2
        return bytes(out)

    def text(self):
        return self.dechunked().decode("utf-8", "replace")

    def sse_events(self):
        events = []
        for line in self.text().splitlines():
            s = line.strip()
            if s.startswith("data: ") and s != "data: [DONE]":
                events.append(json.loads(s[6:]))
        return events

    def done_count(self):
        return sum(1 for line in self.text().splitlines() if line.strip() == "data: [DONE]")


def make_spy_handler(
    router,
    captured=None,
    *,
    owui_stream=False,
    spy_dispatch=True,
    headers=None,
    sse_started=False,
    html_footer_fn=None,
):
    """Build an offline router.Handler instance that never opens sockets or writes logs/ledger."""
    class _SpyHandler(router.Handler):
        def __init__(self):
            self.connection = None
            self.headers = dict(headers or {})
            self.wfile = CaptureWriter()
            self.path = "/v1/chat/completions"
            self._sse_started = sse_started
            self.close_connection = False
            self.sent_responses = []
            self.sent_headers = []
            self.recorded = []

        def send_response(self, code, message=None):
            self.sent_responses.append(code)

        def send_header(self, keyword, value):
            self.sent_headers.append((keyword, value))

        def end_headers(self):
            pass

        def _is_openwebui_stream(self, door, body):
            if owui_stream is None:
                return super()._is_openwebui_stream(door, body)
            return bool(owui_stream)

        def _record(self, entry, body, payload, started, status):
            self.recorded.append({"entry": dict(entry), "status": status})

    if captured is not None and spy_dispatch:
        def _dispatch(self, path, door, body, tier, model, thinking, budget, models, entry):
            captured.append({
                "path": path,
                "door": door,
                "body": body,
                "tier": tier,
                "model": model,
                "thinking": thinking,
                "budget": budget,
                "models": models,
                "entry": dict(entry),
                "swap": entry.get("swap"),
                "reason": entry.get("reason", ""),
                "selected_model_id": entry.get("_owui_selected_model"),
            })
            return "ok"
        _SpyHandler._dispatch = _dispatch
    elif captured is not None:
        def _forward(self, path, body, entry):
            captured.append({"via": "forward", "path": path, "body": body, "entry": dict(entry)})
            return "ok"

        def _forward_translated(self, body, model, budget, entry):
            captured.append({"via": "translated", "body": body, "model": model, "budget": budget, "entry": dict(entry)})
            return "ok"

        _SpyHandler._forward = _forward
        _SpyHandler._forward_translated = _forward_translated

    if html_footer_fn is not None:
        _SpyHandler._html_footer_with_repair = staticmethod(html_footer_fn)

    return _SpyHandler()


def ephemeral_port(host="127.0.0.1"):
    """Return an available ephemeral loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def wait_until(predicate, timeout=2.0, step=0.02):
    """Poll `predicate()` until truthy or `timeout` seconds elapse."""
    deadline = time.monotonic() + timeout
    while True:
        val = predicate()
        if val:
            return val
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)
