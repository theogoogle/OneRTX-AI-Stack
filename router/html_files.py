"""Complete HTML answers from the coding models: save them as files, serve them, check them in a headless browser.

Why (2026-11-07): the user got 2,000-line apps as code in the chat with no file or link ("where is it?"), and a broken app
gave him nothing to tell the model. Now the router saves the file, adds a link (PC and phone, over the tailnet) and the
result of a quick browser check (page errors with line numbers, a screen still covered after clicking Start), with a
reply he can paste to get it fixed.

Files are served by a small separate server (127.0.0.1:4001; `tailscale serve --https=8443` publishes it to the
tailnet only). A separate port is a separate browser origin: a generated page cannot read Open WebUI's login token or
call the router's API with it.
"""
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import local_guard  # noqa: E402  (refuses foreign hosts / disallowed origins)
import rich_ui      # noqa: E402  (native Open WebUI SSE status events)

GENERATED_DIR = Path.home() / "AI" / "generated"
FILES_HOST, FILES_PORT = "127.0.0.1", int(os.environ.get("HTML_FILES_PORT", "4001"))
ALLOW_INDEX = os.environ.get("HTML_FILES_ALLOW_INDEX", "0") == "1"
TAILNET_HTTPS_PORT = 8443
TAILNET_HOSTNAME = "<pc-name>.<tailnet>.ts.net"     # the name `tailscale serve` forwards for the phone link
PLAYWRIGHT = Path.home() / "AI" / "playwright-mcp" / "node_modules" / "playwright"
CHECK_JS = Path(__file__).with_name("html_check.js")
CHECK_TIMEOUT_S = 75
NO_WINDOW = 0x08000000          # CREATE_NO_WINDOW: the router runs under pythonw, no console flashes

HTML_BLOCK = re.compile(r"```[ \t]*(?:html|htm)?[^\n]*\n(.*?)```", re.S | re.I)
SEARCH_REPLACE_RE = re.compile(
    r"<{5,9}[ \t]*SEARCH[^\n]*\n(.*?)\n={5,9}[ \t]*\n(.*?)\n>{5,9}[ \t]*REPLACE",
    re.S,
)
ERR_LINE_RE = re.compile(r"(?:\bline\s+|:)(\d{1,5})\b", re.I)
ERR_IDENT_RE = re.compile(
    r"(?:Identifier\s+['\"`]([A-Za-z_$][\w$]*)['\"`]"
    r"|([A-Za-z_$][\w$]*)\s+is\s+not\s+(?:defined|a\s+function)"
    r"|reading\s+['\"`]([A-Za-z_$][\w$]*)['\"`])"
)
_base = {"url": None, "at": 0.0}
_base_lock = threading.Lock()
PUBLIC_BASE_TTL_S = 3600
STREAM_CHUNK_SIZE = 65536
LINE_REF = re.compile(r"\blines?\s+(\d{1,5})\b", re.I)
EXCERPT_RADIUS = 10
_REMINDER_BLOCKS = re.compile(r"<system-reminder>.*?</system-reminder>", re.S | re.I)
HTML_REPAIR_THINK_BUDGET = 3000


def extract_html(text):
    """The largest complete HTML document in a model answer (fenced or bare), else None."""
    best = None
    for code in HTML_BLOCK.findall(text or ""):
        low = code.lower()
        if ("<!doctype html" in low or "<html" in low) and "</html>" in low and (best is None or len(code) > len(best)):
            best = code
    if best is None:
        m = re.search(r"(<!DOCTYPE html.*</html>|<html\b.*</html>)", text or "", re.S | re.I)
        best = m.group(1) if m else None
    return best


def _msg_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def find_latest_html(messages, min_lines=30):
    """Latest complete HTML document (>= min_lines) in conversation messages (assistant or pasted by user)."""
    for m in reversed(messages or []):
        if m.get("role") in ("assistant", "user"):
            h = extract_html(_msg_text(m.get("content")))
            if h and h.count("\n") + 1 >= min_lines:
                return h
    return None


def extract_search_replace(text):
    """Return list of (search_str, replace_str) blocks from `<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE`."""
    norm = (text or "").replace("\r\n", "\n")
    return SEARCH_REPLACE_RE.findall(norm)


def apply_search_replace(base_html, reply_text):
    """Apply `SEARCH / REPLACE` blocks from `reply_text` onto `base_html`.
    Returns `(merged_html, applied_count, total_blocks)`."""
    blocks = extract_search_replace(reply_text)
    if not blocks or not base_html:
        return None, 0, len(blocks)
    cur = base_html.replace("\r\n", "\n")
    applied = 0
    for s_raw, r_raw in blocks:
        if s_raw and s_raw in cur:
            cur = cur.replace(s_raw, r_raw, 1)
            applied += 1
            continue
        # Fallback: match stripped lines uniquely if indentation shifted slightly
        s_lines = [ln.strip() for ln in s_raw.split("\n")]
        while s_lines and not s_lines[0]:
            s_lines.pop(0)
        while s_lines and not s_lines[-1]:
            s_lines.pop()
        if not s_lines:
            continue
        cur_lines = cur.split("\n")
        cur_stripped = [ln.strip() for ln in cur_lines]
        n = len(s_lines)
        hits = [i for i in range(len(cur_lines) - n + 1) if cur_stripped[i:i + n] == s_lines]
        if len(hits) == 1:
            idx = hits[0]
            cur_lines[idx:idx + n] = r_raw.split("\n")
            cur = "\n".join(cur_lines)
            applied += 1
    if applied == 0:
        return None, 0, len(blocks)
    return cur, applied, len(blocks)


def numbered_error_excerpts(html, errors, covered=None, radius=14, max_windows=5):
    """Build compact numbered line excerpts around line numbers & identifiers named in browser errors."""
    lines = (html or "").replace("\r\n", "\n").split("\n")
    if not lines:
        return ""
    target_lines = set()
    idents = set()
    for err in errors or []:
        for m in ERR_LINE_RE.findall(str(err)):
            ln = int(m)
            if 1 <= ln <= len(lines):
                target_lines.add(ln)
        for g in ERR_IDENT_RE.findall(str(err)):
            ident = next((x for x in g if x), "")
            if len(ident) >= 3:
                idents.add(ident)
    if covered:
        cov_id = str(covered).lstrip("#.").split()[0].strip()
        if len(cov_id) >= 3:
            idents.add(cov_id)
    for ident in sorted(idents):
        pat = re.compile(r"\b" + re.escape(ident) + r"\b")
        matches = [i + 1 for i, ln in enumerate(lines) if pat.search(ln)]
        for ln in matches[:4]:
            target_lines.add(ln)
    if not target_lines:
        return ""
    # Merge overlapping [ln - radius, ln + radius] ranges
    intervals = []
    for ln in sorted(target_lines):
        lo, hi = max(1, ln - radius), min(len(lines), ln + radius)
        if intervals and lo <= intervals[-1][1] + 3:
            intervals[-1][1] = max(intervals[-1][1], hi)
        else:
            intervals.append([lo, hi])
    parts = []
    for lo, hi in intervals[:max_windows]:
        snippet = "\n".join(f"{i:5d}| {lines[i - 1]}" for i in range(lo, hi + 1))
        parts.append(f"Lines {lo}-{hi} (of {len(lines)}):\n```html\n{snippet}\n```")
    return "\n\n".join(parts)


def _slug(html):
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    s = unicodedata.normalize("NFKD", m.group(1) if m else "app").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48] or "app"


def save(html):
    day = time.strftime("%Y-%m-%d")
    folder = GENERATED_DIR / day
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%H%M%S")
    base_name = f"{stamp}-{_slug(html)}"
    for attempt in range(32):
        suffix = "" if attempt == 0 else f"-{secrets.token_hex(2)}"
        name = f"{base_name}{suffix}.html"
        path = folder / name
        try:
            with path.open("x", encoding="utf-8") as f:
                f.write(html)
            return path, f"{day}/{name}"
        except FileExistsError:
            continue
    name = f"{base_name}-{secrets.token_hex(4)}.html"
    path = folder / name
    path.write_text(html, encoding="utf-8")
    return path, f"{day}/{name}"


def public_base():
    """https://<this PC>.ts.net:8443 when tailscale serves the files port, else the local address (cached 1 h)."""
    with _base_lock:
        if _base["url"] and time.time() - _base["at"] < PUBLIC_BASE_TTL_S:
            return _base["url"]
        url = f"http://{FILES_HOST}:{FILES_PORT}"
        exe = shutil.which("tailscale")
        try:
            if exe:
                st = json.loads(subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=10,
                                               creationflags=NO_WINDOW).stdout or "{}")
                dns = ((st.get("Self") or {}).get("DNSName") or "").rstrip(".")
                serve = subprocess.run([exe, "serve", "status"], capture_output=True, text=True, timeout=10,
                                       creationflags=NO_WINDOW).stdout
                if dns and f":{TAILNET_HTTPS_PORT}" in serve and f":{FILES_PORT}" in serve:
                    url = f"https://{dns}:{TAILNET_HTTPS_PORT}"
        except Exception:
            pass
        _base.update(url=url, at=time.time())
        return url


def _kill_tree_fallback(proc, job=None):
    if proc is None:
        return
    if proc.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                creationflags=NO_WINDOW,
            )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _check_job_helpers():
    try:
        import northcua_harness
        return northcua_harness._attach_kill_on_close_job, northcua_harness._kill_process_tree
    except Exception:
        return (lambda _proc: None), _kill_tree_fallback


def check(path):
    """Headless browser check (html_check.js). Returns its JSON, or None when the check cannot run."""
    node = shutil.which("node")
    if not node or not PLAYWRIGHT.exists() or not CHECK_JS.exists():
        return None
    attach_job, kill_tree = _check_job_helpers()
    proc = None
    job = None
    try:
        proc = subprocess.Popen(
            [node, str(CHECK_JS), str(PLAYWRIGHT), str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
        )
        job = attach_job(proc)
        stdout, stderr = proc.communicate(timeout=CHECK_TIMEOUT_S)
        lines = [ln for ln in (stdout or "").splitlines() if ln.startswith("{")]
        return json.loads(lines[-1]) if lines else {"failed": (stderr or "no output")[-300:]}
    except subprocess.TimeoutExpired:
        return {"failed": f"the check took more than {CHECK_TIMEOUT_S} s"}
    except Exception as e:
        return {"failed": f"{e.__class__.__name__}: {e}"}
    finally:
        if proc is not None or job is not None:
            kill_tree(proc, job)
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


def resolve_and_check(answer_text, base_html=None):
    """Extract complete HTML (or merge SEARCH/REPLACE patches onto `base_html`), save & run browser check.
    Returns `(html, path, rel, res, merged_blocks)` or `(None, None, None, None, 0)`."""
    html = extract_html(answer_text)
    merged_blocks = 0
    if not html and base_html:
        merged, applied, _total = apply_search_replace(base_html, answer_text)
        if merged and applied > 0:
            html, merged_blocks = merged, applied
    if not html:
        return None, None, None, None, 0
    path, rel = save(html)
    res = check(path)
    return html, path, rel, res, merged_blocks


def format_footer(path, rel, res, merged_blocks=0, auto_repaired=False):
    url = f"{public_base()}/{quote(rel)}"
    notes = []
    if merged_blocks:
        notes.append(f"merged {merged_blocks} surgical patch{'es' if merged_blocks > 1 else ''}")
    if auto_repaired:
        notes.append("auto-repaired browser error")
    extra = f" · *({', '.join(notes)})*" if notes else ""
    md = [f"\n\n---\n**📄 Saved:** [{path.name}]({url}) (opens in your browser, also on your phone){extra} · on this PC: `{path}`"]
    info = {"html_file": str(path)}
    if merged_blocks:
        info["surgical_merged"] = merged_blocks
    if auto_repaired:
        info["html_repaired"] = True
    if res is None or res.get("failed"):
        md.append(f"**🔎 Browser check:** could not run ({(res or {}).get('failed', 'node or Playwright missing')}).")
        info["html_check"] = "not run"
        return "\n\n".join(md), info
    errors, clicked, covered = res.get("errors") or [], res.get("clicked"), res.get("covered")
    if not errors and not covered:
        done = f', clicked "{clicked}"' if clicked else ""
        shown = " and the 3D view is visible" if res.get("canvas") else ""
        md.append(f"**🔎 Browser check:** ✅ it opens with no errors{done}{shown}. "
                  "(An automatic check: it cannot judge how it looks or whether every feature works.)")
        info["html_check"] = "ok"
        return "\n\n".join(md), info
    md.append("**🔎 Browser check: ⚠️ problem found**")
    md += [f"- `{e}`" for e in errors[:5]]
    if covered:
        md.append(f"- After {'clicking “' + clicked + '”' if clicked else 'loading'}, the 3D view is still hidden "
                  f"behind `{covered}`: the page is probably stuck.")
    if errors:
        say = f"The browser shows this error: {errors[0]}. Find the cause, fix it and send the surgical patch."
    else:
        say = (f"After {'I click “' + clicked + '”' if clicked else 'it loads'}, the page stays on {covered}. "
               "Trace step by step what runs at that moment and fix the cause.")
    md.append(f"To get it fixed, reply: *{say}*")
    info["html_check"] = f"{len(errors)} error(s)" + (", covered" if covered else "")
    return "\n\n".join(md), info


def _user_text(content):
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"]
    return _REMINDER_BLOCKS.sub("", "\n".join(parts)).strip()


def add_code_excerpts(body, *, user_text_fn=None):
    """'... (line 601, called from line 999)' in the user's message: attach those lines of the app from this chat,
    numbered, so the coding model does not try to count 1,300+ lines from memory and loop."""
    utext = user_text_fn or _user_text
    messages = (body or {}).get("messages") or []
    idx = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if idx is None:
        return None
    nums = sorted({int(n) for n in LINE_REF.findall(utext(messages[idx].get("content")))})[:4]
    if not nums:
        return None
    html = next(
        (
            h
            for h in (
                extract_html(utext(m.get("content")))
                for m in reversed(messages[:idx])
                if m.get("role") == "assistant"
            )
            if h
        ),
        None,
    )
    if not html:
        return None
    lines = html.split("\n")
    parts = []
    for n in nums:
        if 1 <= n <= len(lines):
            lo, hi = max(1, n - EXCERPT_RADIUS), min(len(lines), n + EXCERPT_RADIUS)
            parts.append(
                f"Lines {lo}-{hi}:\n```\n"
                + "\n".join(f"{i:5}| {lines[i - 1]}" for i in range(lo, hi + 1))
                + "\n```"
            )
    if not parts:
        return None
    note = (
        "\n\n[Added by the router: the lines mentioned above, from the latest version of the file in this chat "
        f"({len(lines)} lines), with their real line numbers. Do not count lines yourself.]\n\n"
        + "\n\n".join(parts)
    )
    c = messages[idx].get("content")
    if isinstance(c, list):
        c.append({"type": "text", "text": note})
    else:
        messages[idx]["content"] = str(c or "") + note
    return nums


def auto_repair_html_once(
    orig_html,
    report,
    model,
    *,
    path=None,
    lmstudio_host="127.0.0.1",
    lmstudio_port=1234,
    think_budget=HTML_REPAIR_THINK_BUDGET,
    max_attempts=2,
    timeout_s=240,
    log_fn=None,
    count_internal_fn=None,
    check_fn=None,
):
    """Targeted surgical fix pass(es) on the already-loaded coding model when html_check.js catches an error.
    Runs a 2nd pass strictly when pass 1 fixed a parse-time SyntaxError and uncovered a runtime/overlay issue.
    Returns `(html, report, improved)`."""
    if not orig_html:
        return orig_html, report, False
    cur_html, cur_res, improved = orig_html, report, False
    if (cur_res or {}).get("failed") or (not (cur_res or {}).get("errors") and not (cur_res or {}).get("covered")):
        return cur_html, cur_res, False
    checker = check_fn or check
    attempts = max(1, int(max_attempts))
    tmp_ctx = tempfile.TemporaryDirectory(prefix="html-repair-") if path is None else None
    try:
        target_path = Path(tmp_ctx.name) / "repair.html" if tmp_ctx is not None else Path(path)
        for attempt in range(attempts):
            errs = list((cur_res or {}).get("errors") or [])
            covered = (cur_res or {}).get("covered")
            if (cur_res or {}).get("failed") or (not errs and not covered):
                break
            excerpts = numbered_error_excerpts(cur_html, errs, covered=covered, radius=16)
            prob_lines = [f"- {e}" for e in errs[:4]]
            if covered:
                prob_lines.append(
                    f"- After startup, the page remains covered behind `{covered}` (likely stuck overlay/handler)."
                )
            ctx = excerpts if excerpts else f"Full HTML ({len(cur_html.splitlines())} lines):\n```html\n{cur_html}\n```"
            prompt = (
                "Fix the JavaScript/HTML runtime or syntax error(s) in this single-file browser app using minimal exact "
                "`<<<<<<< SEARCH` / `=======` / `>>>>>>> REPLACE` patch block(s). Do NOT rewrite the whole file and do NOT "
                "include line-number prefixes (`  123| `) inside SEARCH or REPLACE.\n\n"
                "Browser check findings:\n" + "\n".join(prob_lines) + "\n\n" + ctx
            )
            rbody = {
                "model": model,
                "stream": False,
                "max_tokens": int(think_budget) + 6144,
                "thinking": {"type": "enabled", "budget_tokens": int(think_budget)},
                "system": "Output only exact `<<<<<<< SEARCH` / `=======` / `>>>>>>> REPLACE` patch blocks that fix the error.",
                "messages": [{"role": "user", "content": prompt}],
            }
            conn = http.client.HTTPConnection(lmstudio_host, lmstudio_port, timeout=timeout_s)
            try:
                conn.request(
                    "POST",
                    "/v1/messages",
                    json.dumps(rbody).encode(),
                    {"Content-Type": "application/json", "anthropic-version": "2023-06-01"},
                )
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status != 200:
                    break
                rdata = json.loads(raw)
                if count_internal_fn:
                    count_internal_fn(rdata, model, "html auto-repair")
                reply_txt = "".join(
                    b.get("text", "") for b in (rdata.get("content") or []) if isinstance(b, dict) and b.get("type") == "text"
                )
                cand_html, applied, _tot = apply_search_replace(cur_html, reply_txt)
                if not cand_html:
                    cand_html = extract_html(reply_txt)
                if not cand_html or cand_html == cur_html:
                    break
                target_path.write_text(cand_html, encoding="utf-8")
                new_res = checker(target_path)
                old_bad = (len(errs), 1 if covered else 0)
                new_errs = list((new_res or {}).get("errors") or [])
                new_bad = (len(new_errs), 1 if (new_res or {}).get("covered") else 0)
                if new_res and not new_res.get("failed") and new_bad < old_bad:
                    if log_fn:
                        log_fn(
                            f"html auto-repair pass {attempt + 1} succeeded ({model}, {applied} patch block(s)): "
                            f"{old_bad} -> {new_bad}"
                        )
                    had_syntax = any("SyntaxError" in str(e) for e in errs)
                    still_syntax = any("SyntaxError" in str(e) for e in new_errs)
                    cur_html, cur_res, improved = cand_html, new_res, True
                    if (
                        attempt + 1 < attempts
                        and had_syntax
                        and not still_syntax
                        and (new_errs or new_res.get("covered"))
                    ):
                        continue
                    break
                target_path.write_text(cur_html, encoding="utf-8")
                if log_fn:
                    log_fn(f"html auto-repair pass {attempt + 1} did not improve ({old_bad} -> {new_bad}); reverted")
                break
            except Exception as e:
                try:
                    target_path.write_text(cur_html, encoding="utf-8")
                except OSError:
                    pass
                if log_fn:
                    log_fn(f"html auto-repair pass {attempt + 1} failed ({e.__class__.__name__}: {e})")
                break
            finally:
                conn.close()
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return cur_html, cur_res, improved


def _has_structured_response_format(body):
    rf = body.get("response_format") if isinstance(body, dict) else None
    return isinstance(rf, dict) and rf.get("type") in ("json_schema", "json_object")


def html_footer_with_repair(
    text,
    body,
    model,
    *,
    entry=None,
    is_internal_fn=None,
    has_external_tools_fn=None,
    repair_models=None,
    emit_fn=None,
    status_fn=None,
    repair_fn=None,
    log_fn=None,
):
    """Resolve complete HTML or surgical SEARCH/REPLACE patches, verify in headless Chromium, run targeted
    auto-repair when errors/stuck overlays are detected, update `entry` metadata, and return the Markdown footer."""
    if is_internal_fn and is_internal_fn(body):
        return None
    if has_external_tools_fn and has_external_tools_fn(body):
        return None
    if _has_structured_response_format(body):
        return None
    low = (text or "").lower()
    if (
        "</html>" not in low
        and ">>>>>>> replace" not in low
        and (">>>>>" not in low or not SEARCH_REPLACE_RE.search((text or "").replace("\r\n", "\n")))
    ):
        return None
    try:
        if status_fn:
            status_fn(rich_ui.status_event("🧪 Verifying generated app in headless Chromium…", done=False))
        msgs = (body.get("messages") or []) if isinstance(body, dict) else []
        base_html = find_latest_html(msgs, min_lines=30)
        html, path, rel, res, merged = resolve_and_check(text, base_html=base_html)
        if not html:
            if status_fn:
                status_fn(rich_ui.status_event("Ready", done=True, hidden=True))
            return None
        auto_repaired = False
        errs = list((res or {}).get("errors") or [])
        covered = (res or {}).get("covered")
        can_repair = (repair_models is None) or (model in repair_models)
        if res and not res.get("failed") and (errs or covered) and can_repair:
            issue = errs[0][:110] if errs else f"stuck behind {covered}"
            if status_fn:
                status_fn(rich_ui.status_event(f"🔧 Auto-repairing browser error ({issue[:60]})…", done=False))
            if emit_fn:
                emit_fn(
                    f"\n\n> 🔧 **Browser self-check caught an issue** (`{issue}`) — running 1 automatic fix pass...\n"
                )
            if repair_fn is not None:
                html, res, auto_repaired = repair_fn(html, res, model, path=path)
            else:
                html, res, auto_repaired = auto_repair_html_once(html, res, model, path=path, log_fn=log_fn)
        if status_fn:
            final_errs = list((res or {}).get("errors") or [])
            ok_check = bool(res and not res.get("failed") and not final_errs and not (res or {}).get("covered"))
            status_fn(
                rich_ui.status_event(
                    "✅ Verified in headless Chromium" if ok_check else "🧪 Browser check completed",
                    done=True,
                )
            )
        md, info = format_footer(path, rel, res, merged_blocks=merged, auto_repaired=auto_repaired)
        if entry is not None and info:
            entry.update(info)
        return md
    except Exception as e:
        if log_fn:
            log_fn(f"html_files failed: {e.__class__.__name__}: {e}")
        return None


# ---------------------------------------------------------------- file server (127.0.0.1:4001, GET/HEAD only)
SERVED_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _parse_byte_range(header_val, total_len):
    """Parse HTTP `Range: bytes=start-end` header; returns `(start, end)` inclusive or `None` if invalid/absent."""
    if not header_val or total_len <= 0:
        return None
    m = re.match(r"^\s*bytes=(\d*)-(\d*)\s*$", str(header_val))
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):
        suffix = int(m.group(2))
        if suffix <= 0:
            return None
        return max(0, total_len - suffix), total_len - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else total_len - 1
    if start >= total_len or end < start:
        return "invalid"
    return start, min(end, total_len - 1)


class _Files(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self._handle(send_body=True)

    def do_HEAD(self):
        self._handle(send_body=False)

    def _handle(self, send_body=True):
        # block_cross_site=False: :4001/:8443 serves inline <audio>, <img>, and links opened from PC Open WebUI
        # (http://127.0.0.1:8282 -> https://<tailnet>:8443), which sends Sec-Fetch-Site: cross-site.
        reason = local_guard.refuse_reason(
            self.headers,
            extra_hostnames=(TAILNET_HOSTNAME,),
            block_cross_site=False,
        )
        if reason:
            return self._send(403, f"Forbidden: {reason}".encode(), "text/plain; charset=utf-8", send_body=send_body)
        path_part, _, query = self.path.partition("?")
        rel = unquote(path_part).lstrip("/")
        if rel in ("", "index.html"):
            host_hdr = local_guard._hostname(self.headers.get("Host"))
            if ALLOW_INDEX and host_hdr in local_guard.LOCAL_HOSTNAMES:
                return self._index(send_body=send_body)
            return self._send(404, b"Not found", "text/plain; charset=utf-8", send_body=send_body)
        try:
            root = GENERATED_DIR.resolve()
            path = (GENERATED_DIR / rel).resolve()
            ctype = SERVED_MEDIA_TYPES.get(path.suffix.lower())
            ok = bool(ctype) and path.is_file() and root in path.parents
        except (OSError, ValueError):
            ok, ctype = False, None
        if not ok:
            return self._send(404, b"Not found", "text/plain; charset=utf-8", send_body=send_body)
        try:
            size = path.stat().st_size
        except OSError:
            return self._send(404, b"Not found", "text/plain; charset=utf-8", send_body=send_body)
        if path.suffix.lower() == ".html":
            return self._send_file(200, path, ctype, 0, size, send_body=send_body)
        qs = parse_qs(query, keep_blank_values=True) if query else {}
        media_headers = {"Accept-Ranges": "bytes"}
        if qs.get("download", [""])[0].lower() in ("1", "true", "yes"):
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", path.name) or "audio.mp3"
            media_headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        rng = _parse_byte_range(self.headers.get("Range"), size)
        if rng == "invalid":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return
        if rng is not None:
            start, end = rng
            length = end - start + 1
            return self._send_file(
                206,
                path,
                ctype,
                start,
                length,
                extra_headers={
                    **media_headers,
                    "Content-Range": f"bytes {start}-{end}/{size}",
                },
                send_body=send_body,
            )
        self._send_file(200, path, ctype, 0, size, extra_headers=media_headers, send_body=send_body)

    def _index(self, send_body=True):
        files = sorted(GENERATED_DIR.rglob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)[:200]
        rows = "".join(
            f'<li><a href="{html_escape(quote(p.relative_to(GENERATED_DIR).as_posix()), quote=True)}">'
            f'{html_escape(p.relative_to(GENERATED_DIR).as_posix())}</a></li>'
            for p in files
        )
        page = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                f"<title>Generated apps</title><body style='font-family:system-ui;margin:16px'>"
                f"<h1>Generated apps &amp; podcast audio</h1><ol>{rows or '<li>none yet</li>'}</ol>")
        self._send(200, page.encode(), "text/html; charset=utf-8", send_body=send_body)

    def _send_headers(self, status, length, ctype, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, status, data, ctype, extra_headers=None, send_body=True):
        self._send_headers(status, len(data), ctype, extra_headers=extra_headers)
        if send_body and data:
            try:
                self.wfile.write(data)
            except OSError:
                pass

    def _send_file(self, status, path, ctype, start, length, extra_headers=None, send_body=True):
        if not send_body:
            self._send_headers(status, length, ctype, extra_headers=extra_headers)
            return
        try:
            f = path.open("rb")
        except OSError:
            return self._send(404, b"Not found", "text/plain; charset=utf-8", send_body=True)
        with f:
            if start:
                f.seek(start)
            self._send_headers(status, length, ctype, extra_headers=extra_headers)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except OSError:
                    break
                remaining -= len(chunk)


def start_server():
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    srv = local_guard.ExclusiveServer((FILES_HOST, FILES_PORT), _Files)
    threading.Thread(target=srv.serve_forever, daemon=True, name="html-files").start()
    return srv
