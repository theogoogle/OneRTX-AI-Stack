"""Single-Condition GPU/VRAM swap guard, CPU-slot tracker, and CPU-model keeper.

Dynamically binds the live ``router`` module via ``configure(router_mod)`` so runtime settings
(``LMSTUDIO_HOST``, ``LMSTUDIO_PORT``) and test monkeypatches on ``router.*`` propagate seamlessly.
Safe to import under ``pythonw -I``.
"""
import http.client
import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import comfy_images  # noqa: E402
import voice_tts     # noqa: E402
from router_prompts import CPU_LOAD, CPU_MODELS  # noqa: E402

IMAGE_WAIT_S = 1800
SWAP_WAIT_S = 1800
COMFY_HOLD_MB = 600        # ComfyUI holding more VRAM than this (images via its own UI too) gets freed
SIDECAR_PROBE_TTL_S = 8.0
KEEPER_EVERY_S = 60
NO_WINDOW = 0x08000000


class GpuBusyTimeout(TimeoutError):
    """Raised exclusively when waiting for a GPU slot times out (distinct from socket.timeout)."""

# One GPU, three users: LM Studio (chat), ComfyUI (images), and Voice TTS (podcast).
# Single Condition `_gpu` + `_gpu_state["transitioning"]` guarantees deadlock-free exclusive handoffs
# and re-entrant same-model concurrency.
_gpu = threading.Condition()
_gpu_state = {
    "llm_inflight": 0,
    "image_busy": False,
    "comfy_dirty": False,
    "voice_busy": False,
    "voice_dirty": False,
    "transitioning": False,
}
_sidecar_probe_cache = {"comfy_at": 0.0, "voice_at": 0.0}
_model_inflight = {}       # GPU model -> requests in flight (CPU models are never counted here)
_cpu_inflight = 0          # total CPU model requests in flight (mirrored to router._cpu_inflight)
_cpu_model_inflight = {}   # CPU model -> requests in flight (the keeper never reloads one in use)
_keeper_lock = threading.Lock()
_cpu_manual_verified = set()

_router = None


def configure(router_mod):
    """Bind the live router module so runtime globals and test monkeypatches propagate dynamically."""
    global _router
    _router = router_mod


def _r_attr(name, default=None):
    return getattr(_router, name, default) if _router is not None else default


def _log(msg):
    fn = _r_attr("log")
    if callable(fn):
        fn(msg)


def _invalidate():
    fn = _r_attr("_invalidate_model_state")
    if callable(fn):
        fn()


def _http_loaded_model_ids(timeout=2.0):
    """Return the set of loaded LM Studio model IDs via /api/v0/models, or None on error."""
    host = _r_attr("LMSTUDIO_HOST", "127.0.0.1")
    port = _r_attr("LMSTUDIO_PORT", 1234)
    hc_mod = getattr(_router, "http", None)
    conn_cls = hc_mod.client.HTTPConnection if hc_mod is not None else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        conn.request("GET", "/api/v0/models")
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return None
        data = json.loads(raw).get("data")
        if not isinstance(data, list):
            return None
        return {m["id"] for m in data if isinstance(m, dict) and m.get("state") == "loaded" and m.get("id")}
    except Exception:
        return None
    finally:
        conn.close()


def ensure_cpu_models(why="keeper"):
    """Load any missing CPU model; replace a JIT/wrong-GGUF copy by a manual one when idle."""
    cpu_load = _r_attr("CPU_LOAD", CPU_LOAD)
    http_ids_fn = _r_attr("_http_loaded_model_ids", _http_loaded_model_ids)
    sub = _r_attr("subprocess", subprocess)
    comfy = _r_attr("comfy_images", comfy_images)
    with _keeper_lock:
        if why != "startup" and all(ident in _cpu_manual_verified for ident in cpu_load):
            loaded_ids = http_ids_fn()
            if loaded_ids is not None:
                missing = [ident for ident in cpu_load if ident not in loaded_ids]
                if not missing:
                    return
                for ident in missing:
                    _cpu_manual_verified.discard(ident)
            else:
                _cpu_manual_verified.clear()
        try:
            proc = sub.run([comfy.LMS, "ps", "--json"], capture_output=True, text=True,
                           timeout=60, creationflags=NO_WINDOW)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-200:])
            ps = json.loads(proc.stdout or "[]")
        except Exception as e:
            _log(f"keeper ({why}): could not list LM Studio models: {e}")
            return
        loaded = {m.get("identifier"): m for m in ps}
        for ident, (key, ctx, path) in cpu_load.items():
            m = loaded.get(ident)
            if m and m.get("ttlMs") is None and m.get("path") == path:
                _cpu_manual_verified.add(ident)
                continue                                # loaded manually with expected GGUF: fine
            _cpu_manual_verified.discard(ident)
            with _gpu:
                busy = _cpu_model_inflight.get(ident, 0)
            if m and (busy or m.get("status") != "idle"):
                continue                                # a JIT/wrong copy in use: replace it later
            if m:
                sub.run([comfy.LMS, "unload", ident], capture_output=True, timeout=120, creationflags=NO_WINDOW)
            r = sub.run([comfy.LMS, "load", key, "--gpu", "off", "--context-length", str(ctx),
                         "--identifier", ident, "-y"], capture_output=True, text=True, timeout=300,
                        creationflags=NO_WINDOW)
            result = "ok" if r.returncode == 0 else "FAILED: " + " ".join((r.stderr or r.stdout).split())[-200:]
            if r.returncode == 0:
                after_proc = sub.run([comfy.LMS, "ps", "--json"], capture_output=True, text=True,
                                     timeout=60, creationflags=NO_WINDOW)
                after = json.loads(after_proc.stdout or "[]") if after_proc.returncode == 0 else []
                loaded_m = next((x for x in after if x.get("identifier") == ident), None)
                got = loaded_m.get("path") if loaded_m else None
                if got != path:
                    sub.run([comfy.LMS, "unload", ident], capture_output=True, timeout=120, creationflags=NO_WINDOW)
                    result = f"FAILED: key {key} loaded {got}, expected {path}; unloaded it"
                elif loaded_m and loaded_m.get("ttlMs") is None:
                    _cpu_manual_verified.add(ident)
            action = (
                ("replaced the JIT copy of" if m.get("ttlMs") is not None else "replaced the wrong copy of")
                if m
                else "reloaded"
            )
            _log(f"keeper ({why}): {action} {ident} on the CPU ({result})")
            _invalidate()


def _keeper_loop():
    while True:
        time.sleep(KEEPER_EVERY_S)
        try:
            _r_attr("ensure_cpu_models", ensure_cpu_models)("check")
        except Exception as e:
            _log(f"keeper failed: {e.__class__.__name__}: {e}")


def gpu_busy_with(model):
    """The GPU consumer other requests are running on when `model` would have to wait for them, else None."""
    if model in _r_attr("CPU_MODELS", CPU_MODELS):
        return None
    with _gpu:
        if _gpu_state["image_busy"]:
            return "qwen-image-2.1"
        if _gpu_state["voice_busy"]:
            return "voice-tts"
        return next((m for m, n in _model_inflight.items() if n and m != model), None)


def _drain_comfy_if_needed(comfy_dirty, reason_label):
    comfy = _r_attr("comfy_images", comfy_images)
    jobs, held = comfy.status()
    if comfy_dirty or held > COMFY_HOLD_MB:
        waited = 0
        while jobs and waited < IMAGE_WAIT_S:
            time.sleep(2)
            waited += 2
            jobs, held = comfy.status()
        t_free = time.time()
        ok = comfy.free()
        drain_s = round(time.time() - t_free, 2)
        _, after_held = comfy.status() if ok else (0, held)
        vfree = comfy._sys_vram_free_mb() if (ok and hasattr(comfy, "_sys_vram_free_mb")) else -1
        vf_note = f", gpu_free={vfree}MB" if vfree >= 0 else ""
        _log(f"{reason_label}: ComfyUI free {held}->{after_held} MB VRAM{vf_note} "
             f"(queue_wait={waited}s, drain={drain_s}s, {'ok' if ok else 'ComfyUI not reachable'})")
        with _gpu:
            _sidecar_probe_cache["comfy_at"] = time.time()
        return True
    if jobs == 0:
        with _gpu:
            _sidecar_probe_cache["comfy_at"] = time.time()
    return False


def _drain_sidecars_for_llm(comfy_dirty, voice_dirty):
    """Free ComfyUI/Voice VRAM before an LLM takes the GPU, caching idle non-dirty probes for SIDECAR_PROBE_TTL_S."""
    now = time.time()
    with _gpu:
        need_comfy = comfy_dirty or (now - _sidecar_probe_cache["comfy_at"] >= SIDECAR_PROBE_TTL_S)
        need_voice = voice_dirty or (now - _sidecar_probe_cache["voice_at"] >= SIDECAR_PROBE_TTL_S)
    if need_comfy:
        _drain_comfy_if_needed(comfy_dirty, "images")
    if need_voice:
        voice = _r_attr("voice_tts", voice_tts)
        eng, v_held = voice.status()
        if voice_dirty or v_held:
            ok = voice.unload()
            _log(f"voice: unloaded {eng or 'worker'} VRAM for LM Studio ({'ok' if ok else 'voice-tts not reachable'})")
        with _gpu:
            _sidecar_probe_cache["voice_at"] = time.time()


def _maybe_unload_lms_for_sidecar(need_vram_mb, why):
    comfy = _r_attr("comfy_images", comfy_images)
    free_mb = comfy.vram_free_mb()
    if 0 <= free_mb < need_vram_mb:
        gone = comfy.unload_lmstudio_gpu_models(_log)
        _invalidate()
        keep_fn = _r_attr("ensure_cpu_models", ensure_cpu_models)
        threading.Thread(target=keep_fn, args=(why,), daemon=True).start()
        return f"unloaded {', '.join(gone) or 'nothing'} (only {free_mb} MB VRAM free)"
    return f"{free_mb} MB VRAM free, nothing unloaded"


def _release_llm_slot(model, clear_transitioning=False):
    with _gpu:
        rem = _model_inflight.get(model, 0) - 1
        if rem > 0:
            _model_inflight[model] = rem
        else:
            _model_inflight.pop(model, None)
        _gpu_state["llm_inflight"] = max(0, _gpu_state["llm_inflight"] - 1)
        if clear_transitioning:
            _gpu_state["transitioning"] = False
        _gpu.notify_all()


@contextmanager
def gpu_llm_slot(model, timeout=SWAP_WAIT_S):
    """Acquire an atomic GPU slot for `model` (re-entrant/concurrent for same model; waits for other GPU users)."""
    t0 = time.time()
    with _gpu:
        ok = _gpu.wait_for(
            lambda: (
                not _gpu_state["transitioning"]
                and not _gpu_state["image_busy"]
                and not _gpu_state["voice_busy"]
                and not any(n for m, n in _model_inflight.items() if m != model)
            ),
            timeout=timeout,
        )
        if not ok:
            raise GpuBusyTimeout("GPU busy timeout")
        need_handoff = _gpu_state["llm_inflight"] == 0
        if need_handoff:
            _gpu_state["transitioning"] = True
        comfy_dirty, voice_dirty = _gpu_state["comfy_dirty"], _gpu_state["voice_dirty"]
        _gpu_state["llm_inflight"] += 1
        _model_inflight[model] = _model_inflight.get(model, 0) + 1
    try:
        if need_handoff:
            _r_attr("_drain_sidecars_for_llm", _drain_sidecars_for_llm)(comfy_dirty, voice_dirty)
            with _gpu:
                _gpu_state.update(comfy_dirty=False, voice_dirty=False, transitioning=False)
                _gpu.notify_all()
    except BaseException:
        _release_llm_slot(model, clear_transitioning=need_handoff)
        raise
    try:
        yield round(time.time() - t0, 1)
    finally:
        _release_llm_slot(model)


@contextmanager
def cpu_slot(model=None):
    """Track a CPU-only request without ever blocking on the GPU or touching ComfyUI/Voice VRAM."""
    global _cpu_inflight
    with _gpu:
        if _router is not None:
            _router._cpu_inflight = getattr(_router, "_cpu_inflight", 0) + 1
            _cpu_inflight = _router._cpu_inflight
        else:
            _cpu_inflight += 1
        if model:
            _cpu_model_inflight[model] = _cpu_model_inflight.get(model, 0) + 1
    try:
        yield
    finally:
        with _gpu:
            if _router is not None:
                _router._cpu_inflight = max(0, getattr(_router, "_cpu_inflight", 1) - 1)
                _cpu_inflight = _router._cpu_inflight
            else:
                _cpu_inflight = max(0, _cpu_inflight - 1)
            if model:
                rem = _cpu_model_inflight.get(model, 0) - 1
                if rem > 0:
                    _cpu_model_inflight[model] = rem
                else:
                    _cpu_model_inflight.pop(model, None)


@contextmanager
def _exclusive_sidecar_slot(busy_key, dirty_key, probe_key, timeout_msg, prepare_fn, timeout=IMAGE_WAIT_S):
    with _gpu:
        ok = _gpu.wait_for(
            lambda: (
                not _gpu_state["transitioning"]
                and not _gpu_state["image_busy"]
                and not _gpu_state["voice_busy"]
                and _gpu_state["llm_inflight"] == 0
            ),
            timeout=timeout,
        )
        if not ok:
            raise GpuBusyTimeout(timeout_msg)
        _gpu_state["transitioning"] = True
        _gpu_state[busy_key] = True
        other_dirty = _gpu_state["voice_dirty" if busy_key == "image_busy" else "comfy_dirty"]
    try:
        gpu_note = prepare_fn(other_dirty)
        with _gpu:
            _gpu_state["transitioning"] = False
            _gpu.notify_all()
    except BaseException:
        with _gpu:
            _gpu_state[busy_key] = False
            _gpu_state["transitioning"] = False
            _gpu.notify_all()
        raise
    try:
        yield gpu_note
    finally:
        with _gpu:
            _gpu_state[busy_key] = False
            _gpu_state[dirty_key] = True
            _gpu_state["transitioning"] = False
            _sidecar_probe_cache[probe_key] = 0.0
            _gpu.notify_all()


@contextmanager
def image_slot(timeout=IMAGE_WAIT_S):
    """Acquire exclusive GPU access for ComfyUI image generation/editing."""
    def _prep(voice_dirty):
        voice = _r_attr("voice_tts", voice_tts)
        comfy = _r_attr("comfy_images", comfy_images)
        eng, v_held = voice.status()
        if voice_dirty or v_held:
            voice.unload()
            with _gpu:
                _gpu_state["voice_dirty"] = False
                _sidecar_probe_cache["voice_at"] = time.time()
            _log(f"voice: unloaded {eng or 'worker'} VRAM for ComfyUI")
        return _maybe_unload_lms_for_sidecar(comfy.IMAGE_VRAM_MB, "after image unload")

    with _exclusive_sidecar_slot(
        "image_busy", "comfy_dirty", "comfy_at",
        "GPU busy timeout waiting for image generation", _prep, timeout=timeout,
    ) as gpu_note:
        yield gpu_note


@contextmanager
def voice_slot(timeout=IMAGE_WAIT_S):
    """Acquire exclusive GPU access for Podcast Voice Studio / TTS."""
    def _prep(comfy_dirty):
        voice = _r_attr("voice_tts", voice_tts)
        if _drain_comfy_if_needed(comfy_dirty, "voice"):
            with _gpu:
                _gpu_state["comfy_dirty"] = False
        return _maybe_unload_lms_for_sidecar(voice.VOICE_VRAM_MB, "after voice unload")

    with _exclusive_sidecar_slot(
        "voice_busy", "voice_dirty", "voice_at",
        "GPU busy timeout waiting for voice TTS", _prep, timeout=timeout,
    ) as gpu_note:
        yield gpu_note
