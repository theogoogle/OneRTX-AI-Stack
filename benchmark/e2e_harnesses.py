"""Tier-3 CLI harness instruction-capture & Open Terminal Win32 Job Object check (V7).

Starts an ephemeral-port (`127.0.0.1:0`) dummy HTTP server that records POST bodies and replies 400
(no model is loaded), points OpenCode (`AGENTS.md` + `shell-powershell.md`) and Claude Code
(`CLAUDE.md` built from `AGENTS.md` + `claude-shell.md`, via both `CLAUDE_CONFIG_DIR` and
`--append-system-prompt-file`) at it, terminates each CLI immediately on its first tool-bearing POST,
and verifies `open-terminal` Win32 Job Object patching (`patch_job_object.py`).
"""
from __future__ import annotations

import argparse, json, os, shutil, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
PROJECTS = HOME / "AI" / "projects"
OPENCODE = Path(os.environ.get("LOCALAPPDATA", str(HOME / "AppData/Local"))) / r"Programs\ai.opencode.desktop\resources\opencode-cli.exe"
OT_DIR = HOME / "AI" / "open-terminal"
CLAUDE_MD, CLAUDE_SETTINGS = OT_DIR / "claude-config" / "CLAUDE.md", OT_DIR / "claude-config" / "settings.json"
PATCH_JOB_PY = OT_DIR / "patch_job_object.py"
OT_SESSIONS_PY = Path(os.environ.get("APPDATA", str(HOME / "AppData/Roaming"))) / r"uv\tools\open-terminal\Lib\site-packages\open_terminal\agents\sessions.py"
JOB_MARKER = "# local patch: Win32 Job Object kill-on-close"
NO_WINDOW = 0x08000000

MARKERS = {
    "core": "## Verify by running",
    "v7_pptx": "## Bespoke PowerPoint presentations",
    "powershell_section": "## Shell: Windows PowerShell 5.1",
    "gitbash_section": "## Shell: the Bash tool is Git Bash",
}
EXPECT = {
    "opencode": {"core": 1, "v7_pptx": 1, "powershell_section": 1, "gitbash_section": 0},
    "claude_openwebui": {"core": 1, "v7_pptx": 1, "powershell_section": 0, "gitbash_section": 1},
    "claude_local": {"core": 1, "v7_pptx": 1, "powershell_section": 0, "gitbash_section": 1},
}

_lock, _captured, _current_tag, _got_tool_post = threading.Lock(), [], ["none"], threading.Event()


class _CaptureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _reply(self, code: int, obj: dict):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply(200, {"object": "list", "data": [{"id": "local-think", "object": "model"}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", "replace")
        with _lock:
            _captured.append({"tag": _current_tag[0], "path": self.path, "body": body})
        self._reply(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "capture test: no model"}})
        if '"tools"' in body:
            _got_tool_post.set()


def _run_harness(tag: str, cmd: list[str], env: dict, cwd: Path, timeout: int = 90) -> tuple[list[dict], str]:
    with _lock:
        _current_tag[0], start = tag, len(_captured)
    _got_tool_post.clear()
    proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        if _got_tool_post.wait(timeout=0.05):
            break
    if proc.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, creationflags=NO_WINDOW)
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
    try:
        out = (proc.stdout.read() or b"").decode("utf-8", "replace") if proc.stdout else ""
    finally:
        if proc.stdout:
            proc.stdout.close()
    with _lock:
        return list(_captured[start:]), out[-600:]


def _report(tag: str, reqs: list[dict], out: str) -> dict | None:
    main_reqs = [r for r in reqs if '"tools"' in r["body"]]
    print(f"\n=== {tag}: {len(reqs)} request(s), {len(main_reqs)} with tools")
    if not main_reqs:
        print("  NO tool-bearing request captured. Output tail:\n ", out.replace("\n", "\n  "))
        return None
    best = max(main_reqs, key=lambda r: len(r["body"]))
    parsed = json.loads(best["body"])
    counts = {k: best["body"].count(json.dumps(v)[1:-1]) for k, v in MARKERS.items()}
    print(f"  path: {best['path']} | model: {parsed.get('model')} | tools: {len(parsed.get('tools') or [])} | V7 markers: {counts}")
    return counts


def check_open_terminal_job_object_patch() -> None:
    assert PATCH_JOB_PY.is_file() and JOB_MARKER in (src := PATCH_JOB_PY.read_text(encoding="utf-8")) and "0x2800" in src
    assert OT_SESSIONS_PY.is_file(), f"Missing {OT_SESSIONS_PY}"
    sess = OT_SESSIONS_PY.read_text(encoding="utf-8")
    for needle in (JOB_MARKER, "_attach_win_job_object(proc)", "_close_win_job_object(proc)"):
        assert needle in sess, f"open_terminal sessions.py missing {needle!r}"
    print("PASS  [job-object] open-terminal sessions.py has Win32 Job Object kill-on-close patch")


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Tier-3 V7 CLI harness instruction capture & Job Object check.")
    ap.add_argument("--only", choices=("all", "opencode", "claude", "job-object"), default="all", help="Subset to run.")
    ap.add_argument("--timeout", type=int, default=90, help="Per-CLI capture timeout in seconds (default: 90).")
    args = ap.parse_args(argv)
    t0 = time.monotonic()

    if args.only in ("all", "job-object"):
        check_open_terminal_job_object_patch()
        if args.only == "job-object":
            return 0

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    results: dict[str, dict | None] = {}
    tmp = Path(tempfile.mkdtemp(prefix="v7capture_"))
    try:
        if args.only in ("all", "opencode"):
            proj = tmp / "oc-project"
            proj.mkdir()
            oc_cfg = {"provider": {"local": {"options": {"baseURL": f"http://127.0.0.1:{port}/v1"}, "models": {
                "background": {"name": "capture", "tool_call": True, "limit": {"context": 65536, "output": 32768}}
            }}}, "small_model": "local/background"}
            (proj / "opencode.json").write_text(json.dumps(oc_cfg), encoding="utf-8")
            reqs, out = _run_harness("opencode", [str(OPENCODE), "run", "--standalone", "--model", "local/background", "Reply with the single word OK."], dict(os.environ), proj, args.timeout)
            results["opencode"] = _report("OpenCode (V7 AGENTS.md + shell-powershell.md)", reqs, out)
        if args.only in ("all", "claude"):
            claude = shutil.which("claude") or shutil.which("claude.cmd") or shutil.which("claude.exe")
            assert claude, "Claude Code CLI not found on PATH"
            cdir, edir = tmp / "claude-config", tmp / "empty-config"
            cdir.mkdir(); edir.mkdir()
            shutil.copy(CLAUDE_MD, cdir); shutil.copy(CLAUDE_SETTINGS, cdir)
            cenv = dict(os.environ, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}", ANTHROPIC_AUTH_TOKEN="local",
                        ANTHROPIC_MODEL="local-auto", ANTHROPIC_DEFAULT_HAIKU_MODEL="local-background",
                        CLAUDE_CODE_MAX_CONTEXT_TOKENS="262144", CLAUDE_CODE_AUTO_COMPACT_WINDOW="220000",
                        CLAUDE_CODE_MAX_OUTPUT_TOKENS="32768", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CONFIG_DIR=str(cdir))
            reqs, out = _run_harness("claude-openwebui", [claude, "-p", "Reply with the single word OK."], cenv, PROJECTS, args.timeout)
            results["claude_openwebui"] = _report("Claude Code via CLAUDE_CONFIG_DIR (Open WebUI path)", reqs, out)
            reqs, out = _run_harness("claude-local", [claude, "--append-system-prompt-file", str(CLAUDE_MD), "-p", "Reply with the single word OK."], dict(cenv, CLAUDE_CONFIG_DIR=str(edir)), PROJECTS, args.timeout)
            results["claude_local"] = _report("Claude Code via --append-system-prompt-file (claude-local path)", reqs, out)
    finally:
        srv.shutdown(); srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)

    checked = {k: EXPECT[k] for k in results}
    passed = sum(1 for k, v in checked.items() if results.get(k) == v)
    print(f"\nRESULT: {passed}/{len(checked)} V7 harness paths matched in {time.monotonic() - t0:.1f}s (port {port})")
    return 0 if passed == len(checked) else 1


if __name__ == "__main__":
    raise SystemExit(main())
