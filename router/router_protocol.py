"""Pure stateless message, token, tool, protocol-translation, context-fitting, and planning helpers.

Zero network I/O, zero mutable globals. Safe to import under ``pythonw -I``.
"""
import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import comfy_images      # noqa: E402  (IMAGE_GEN_TOOLS, _ATTACHED_FILES_RE constants)
import northcua_harness  # noqa: E402  (DESKTOP_TOOLS, HARNESS_TOOLS constants)
import web_search        # noqa: E402  (STRONG_RECENCY_RE, LIVE_WORDS constants)
from router_prompts import (  # noqa: E402
    ADVANCED_DECK_TOOLS,
    AGENT_ONLY_TOOL_NAMES,
    APP_OR_GAME_NOUNS,
    BUILD_REQUEST,
    CODE_EDIT_TOOLS,
    CODE_FENCE,
    CODING_REASON_MARKS,
    CONTEXT_WINDOW,
    FAMILY_TABLE_TOOLS,
    FINISH,
    FLASH_MODEL,
    FLASH_SAMPLING,
    GEMMA_THINK_MIN_MAX_TOKENS,
    GENERIC_CUSTOM_TOOL_SYSTEM,
    GUI_TOOL,
    IMAGE_TOKENS_EST,
    KNOWN_TOOL_BRIEFS,
    KNOWN_TOOL_FALLBACK_DESCS,
    MATH_PROBLEM_RE,
    MODELS,
    MULTIFILE_AGENT_RE,
    OPEN_TERMINAL_GUI_TOOLS,
    OPEN_TERMINAL_MARK,
    OPEN_TERMINAL_PROMPT_RE,
    OPENWEBUI_BUILTIN_MARK,
    OPENWEBUI_TASK,
    OWUI_BUILTIN_TOOL_NAMES,
    QUICK_HOWTO_QA_RE,
    REMINDER_BLOCKS,
    REPLY_ROOM,
    SCREEN_MIN_MAX_TOKENS,
    SIM_3D_WORDS,
    SINGLE_FILE_CHAT_RE,
    SLIDES_CODE_EXCLUDE_RE,
    SLIDES_TOOLS,
    SOFTWARE_WORDS,
    THREED_MIN_MAX_TOKENS,
    THREED_SYSTEM,
    THREED_WORDS,
    TIER_SPECS,
    TOO_LONG_FALLBACK,
    TOOL_SIBLING_GROUPS,
    TRANSLATED_ANSWER_TOKENS,
    UNIFIED_ROUTER_SYSTEM,
    _CURRENT_MARKER_RE,
    _CURRENT_OFFICEHOLDER_RE,
    _FOLLOWUP_CUE_RE,
    _FOLLOWUP_PRONOUN_RE,
    _HTML_WEBAPP_RE,
    _INTERNAL_FLAGS,
    _PROOF_MATH_RE,
    _QUERY_FORMAT_NOISE_RE,
    _WEB_COMPARE_RE,
)


# ---------------------------------------------------------------- message, token & tool helpers
def user_text(content):
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"]
    return REMINDER_BLOCKS.sub("", "\n".join(parts)).strip()


def has_image(content):
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") in ("image", "image_url") for b in content
    )


def _strip_b64_images(obj):
    """Replace base64 image payloads with tiny markers so token estimation counts ~1024 tokens per image."""
    if isinstance(obj, list):
        out, n, changed = [], 0, False
        for item in obj:
            si, c = _strip_b64_images(item)
            out.append(si)
            n += c
            if c:
                changed = True
        return (out if changed else obj), n
    if isinstance(obj, dict):
        t = obj.get("type")
        if t == "image_url":
            iu = obj.get("image_url")
            url = iu.get("url", "") if isinstance(iu, dict) else (iu or "")
            if isinstance(url, str) and url.startswith("data:"):
                return {"type": "image_url", "image_url": {"url": "<img>"}}, 1
        if t == "image" and isinstance(obj.get("source"), dict) and obj["source"].get("type") == "base64":
            return {"type": "image"}, 1
        out, n, changed = {}, 0, False
        for k, v in obj.items():
            sv, c = _strip_b64_images(v)
            out[k] = sv
            n += c
            if c:
                changed = True
        return (out if changed else obj), n
    if isinstance(obj, str) and obj.startswith("data:image/") and ";base64," in obj[:64]:
        return "<img>", 1
    return obj, 0


def estimate_tokens(body):
    msgs, n_imgs = _strip_b64_images(body.get("messages", ""))
    return (
        int(len(json.dumps(msgs)) / 3.5)
        + n_imgs * IMAGE_TOKENS_EST
        + int(len(json.dumps(body.get("system", ""))) / 3.5)
    )


def _input_and_tools_tokens(body):
    return estimate_tokens(body) + int(len(json.dumps(body.get("tools", ""))) / 3.0)


def has_code_history(messages, min_lines=15):
    """True when an earlier assistant answer holds a real code block (an app, a script), not a one-line snippet."""
    for m in messages[:-1]:
        if m.get("role") == "assistant":
            text = user_text(m.get("content"))
            if any(block.count("\n") >= min_lines for block in CODE_FENCE.findall(text)):
                return True
    return False


def has_tool_history(messages):
    """True once the assistant has called a tool in this conversation (Anthropic format)."""
    for m in messages:
        if m.get("role") == "assistant" and isinstance(m.get("content"), list):
            if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in m["content"]):
                return True
    return False


def tool_names(body):
    names = set()
    for t in body.get("tools") or []:
        if isinstance(t, dict):
            names.add((t.get("function") or {}).get("name") or t.get("name") or "")
    return names


def has_external_tools(body):
    """True when the request carries client tools other than Open WebUI's built-in set (e.g. OpenCode's coding tools)."""
    names = tool_names(body)
    return bool(names) and not (OPENWEBUI_BUILTIN_MARK <= names)


def has_structured_response_format(body):
    """True when the caller requested native JSON schema / JSON object output via OpenAI response_format."""
    rf = body.get("response_format") if isinstance(body, dict) else None
    return isinstance(rf, dict) and rf.get("type") in ("json_schema", "json_object")


def is_internal_call(body):
    return isinstance(body, dict) and any(body.get(k) for k in _INTERNAL_FLAGS)


def conversation_key(messages):
    for m in messages:
        if m.get("role") == "user":
            raw = m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])[:4000]
            return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]
    return "none"


def inject_system(body, door, text):
    if door == "anthropic":
        sysp = body.get("system")
        if isinstance(sysp, list):
            sysp.append({"type": "text", "text": text})
        else:
            body["system"] = (str(sysp) + "\n\n" if sysp else "") + text
        return
    msgs = body.setdefault("messages", [])
    if msgs and msgs[0].get("role") in ("system", "developer"):
        c = msgs[0].get("content")
        if isinstance(c, list):
            c.append({"type": "text", "text": text})
        else:
            msgs[0]["content"] = (str(c) + "\n\n" if c else "") + text
    else:
        msgs.insert(0, {"role": "system", "content": text})


def strip_client_effort(body):
    body.pop("reasoning_effort", None)
    oc = body.get("output_config")
    if isinstance(oc, dict):                 # Claude Code's effort setting would override "thinking off"
        oc.pop("effort", None)
        if not oc:
            body.pop("output_config", None)


def _merge_system_parts(body, door):
    """Merge fragmented system/developer blocks into a single leading system block for chat-template compatibility."""
    msgs = body.get("messages") or []
    if door == "anthropic":
        def _text(c):
            return c if isinstance(c, str) else "\n\n".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
        parts = [_text(body.get("system"))] if body.get("system") else []
        parts += [_text(m.get("content")) for m in msgs if m.get("role") == "system"]
        body["messages"] = [m for m in msgs if m.get("role") != "system"]
        if parts:
            body["system"] = "\n\n".join(p for p in parts if p)
        return
    sys_parts = [user_text(m.get("content")) for m in msgs if m.get("role") in ("system", "developer")]
    if len(sys_parts) > 1 or (sys_parts and msgs[0].get("role") not in ("system", "developer")):
        other = [m for m in msgs if m.get("role") not in ("system", "developer")]
        body["messages"] = [{"role": "system", "content": "\n\n".join(p for p in sys_parts if p)}] + other


def computer_use_tools(body):
    """'' or a short reason when the request's tools make it a computer-use (GUI/browser agent) loop."""
    names, computer_tool = [], False
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        if str(t.get("type", "")).startswith("computer_"):     # Anthropic computer-use tool
            computer_tool = True
        names.append(((t.get("function") or {}).get("name") or t.get("name") or "").lower())
    name_set = set(names)
    is_openwebui = OPENWEBUI_BUILTIN_MARK <= name_set
    # Explicit Desktop Use / NorthCUA MCP tools (:8933) always route to NorthCUA, even when Open Terminal is active.
    if any("desktop_use" in n or "northcua_desktop" in n or n.split("__")[-1] in northcua_harness.DESKTOP_TOOLS for n in names):
        return "Desktop Use tool"
    if any("northcua" in n for n in names):
        return "NorthCUA harness tool"
    # External coding agents (Claude Code / OpenCode + Playwright) stay on the coding model (Rule 3 exception).
    if not is_openwebui and any(n.split("__")[-1] in CODE_EDIT_TOOLS for n in names):
        return ""
    if computer_tool:
        return "computer-use tool"
    if is_openwebui and (OPEN_TERMINAL_MARK <= name_set):
        names = [n for n in names if n not in OPEN_TERMINAL_GUI_TOOLS]
    gui = [n for n in names if GUI_TOOL.search(n.split("__")[-1])]
    return f"{len(gui)} GUI/browser tools" if len(gui) >= 2 else ""


def strip_dropped_open_terminal_prompt(body):
    """Remove Open Terminal's injected system prompt once its tools (`run_command`/`write_file`) have been dropped."""
    msgs = body.get("messages")
    if not isinstance(msgs, list) or (OPEN_TERMINAL_MARK & tool_names(body)):
        return False
    changed = False
    new_msgs = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str) and "Use your tools to directly interact with the system" in c:
                cleaned = OPEN_TERMINAL_PROMPT_RE.sub("", c).strip()
                changed = True
                if cleaned:
                    m2 = dict(m)
                    m2["content"] = cleaned
                    new_msgs.append(m2)
                continue
        new_msgs.append(m)
    if changed:
        body["messages"] = new_msgs
    return changed


def is_coding_request(tier, reason):
    """Writing, fixing, or answering about software."""
    if tier in ("3d", "code"):
        return True
    if tier in ("think", "deep", "fast") and any(s in (reason or "") for s in CODING_REASON_MARKS):
        return True
    if tier == "think" and reason == "forced by model name":
        return True
    return False


def needs_coding_brief(tier, reason):
    """True when a chat coding response should get complete-file / surgical-patch instructions."""
    if tier not in ("think", "deep", "3d"):
        return False
    if "quick code Q&A" in (reason or ""):
        return False
    return is_coding_request(tier, reason)


def apply_3d_openai(body):
    """Room for a whole scene + the Three.js system prompt."""
    for k in ("max_tokens", "max_completion_tokens"):
        if k in body:
            body[k] = max(int(body[k] or 0), THREED_MIN_MAX_TOKENS)
    body.setdefault("max_tokens", THREED_MIN_MAX_TOKENS)
    msgs = body.get("messages") or []
    if not any(m.get("role") == "system" for m in msgs):
        body["messages"] = [{"role": "system", "content": THREED_SYSTEM}] + msgs


def thinking_loops(text):
    """Detect repeated reasoning blocks strictly inside the trailing window."""
    n = len(text)
    if n >= 3000:
        w250 = text[-250:]
        if len(w250.strip()) >= 80 and text[-3000:].count(w250) >= 6:
            return True
    if n >= 6000:
        w400 = text[-400:]
        if len(w400.strip()) >= 100 and text[-6000:].count(w400) >= 5:
            return True
    if n >= 12000:
        w600 = text[-600:]
        if len(w600.strip()) >= 120 and text[-12000:].count(w600) >= 5:
            return True
    return False


def _canonical_tool_sig(name, raw_args):
    """Return a canonical (name, sorted-json-or-stripped-str) key for deduplicating identical tool calls."""
    s = (raw_args or "").strip() or "{}"
    try:
        canon = json.dumps(json.loads(s), sort_keys=True, ensure_ascii=False)
    except Exception:
        canon = s
    return (name or "", canon)


def _build_usage_stats(in_tokens, out_tokens, started, first_token_at, entry, ended=None):
    now = ended if ended is not None else time.time()
    wall_s = max(0.05, now - started)
    gen_s = max(0.05, now - (first_token_at or started))
    # Guard against buffered tool_use bursts producing fake 1,000+ tok/s spikes.
    if out_tokens > 0 and (
        (gen_s < 0.25 and wall_s > 0.8 and out_tokens >= 20)
        or (wall_s > 0.8 and (out_tokens / gen_s) > 250.0)
    ):
        gen_s = wall_s
    tok_s = round(out_tokens / gen_s, 1) if out_tokens > 0 else 0.0
    if out_tokens > 0:
        entry["output_tokens"] = out_tokens
        entry["tok_s"] = tok_s
    if in_tokens > 0:
        entry["input_tokens"] = in_tokens
    return {
        "prompt_tokens": in_tokens,
        "completion_tokens": out_tokens,
        "total_tokens": in_tokens + out_tokens,
        "response_token/s": tok_s,
        "generation_time_s": round(gen_s, 1),
    }


# ---------------------------------------------------------------- OpenAI <-> Anthropic translation
def _to_anthropic_content(content):
    if isinstance(content, str):
        return content
    out = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            out.append({"type": "text", "text": p.get("text", "")})
        elif p.get("type") == "image_url":
            iu = p.get("image_url")
            url = iu.get("url", "") if isinstance(iu, dict) else (iu if isinstance(iu, str) else "")
            if not url:
                continue
            m = re.match(r"data:([^;]+);base64,(.*)", url, re.S)
            out.append(
                {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}}
                if m
                else {"type": "image", "source": {"type": "url", "url": url}}
            )
    return out


def _as_blocks(c):
    if isinstance(c, list):
        return c
    return [{"type": "text", "text": c}] if c else []


def _parse_tool_args(raw_args):
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"_raw": raw_args}
    return {}


def _openai_tools_to_anthropic(tools):
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name")
        if not name:
            continue
        schema = fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        if "type" not in schema:
            schema = {"type": "object", **schema}
        spec = {"name": name, "input_schema": schema}
        if fn.get("description"):
            spec["description"] = str(fn["description"])
        out.append(spec)
    return out


def openai_to_anthropic(body, model, budget):
    keep_tools = bool(body.get("tools")) and body.get("tool_choice") != "none"
    atools = _openai_tools_to_anthropic(body.get("tools")) if keep_tools else []
    keep_tools = bool(atools)
    seen_tool_ids = set()
    system, messages = [], []
    for m in body.get("messages") or []:
        role = m.get("role")
        if role in ("system", "developer"):
            txt = m["content"] if isinstance(m.get("content"), str) else user_text(m.get("content"))
            if txt:
                system.append(txt)
            continue
        if role == "tool":
            tc_id = str(m.get("tool_call_id") or "")
            res_text = user_text(m.get("content")) if isinstance(m.get("content"), list) else str(m.get("content") or "")
            if keep_tools and tc_id and tc_id in seen_tool_ids:
                role = "user"
                content = [{"type": "tool_result", "tool_use_id": tc_id, "content": res_text}]
            else:
                role, content = "user", "[tool result]\n" + res_text
        elif role == "assistant" and m.get("tool_calls"):
            if keep_tools:
                blocks = []
                txt_part = _to_anthropic_content(m.get("content"))
                if txt_part:
                    blocks.extend(_as_blocks(txt_part))
                for tc in m.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    tc_id = str(tc.get("id") or ("call_" + uuid.uuid4().hex[:12]))
                    seen_tool_ids.add(tc_id)
                    blocks.append({
                        "type": "tool_use",
                        "id": tc_id,
                        "name": str(fn.get("name") or "tool"),
                        "input": _parse_tool_args(fn.get("arguments")),
                    })
                content = blocks
            elif not user_text(m.get("content")):
                calls = ", ".join((c.get("function") or {}).get("name", "?") for c in m["tool_calls"])
                content = f"[called tools: {calls}]"
            else:
                content = _to_anthropic_content(m.get("content"))
        elif role in ("user", "assistant"):
            content = _to_anthropic_content(m.get("content"))
        else:
            continue
        if not content:
            continue
        if messages and messages[-1]["role"] == role:     # Anthropic format alternates user/assistant
            messages[-1]["content"] = _as_blocks(messages[-1]["content"]) + _as_blocks(content)
        else:
            messages.append({"role": role, "content": content})
    max_tokens = int(body.get("max_tokens") or body.get("max_completion_tokens") or 0)
    want_max = max(max_tokens, budget + TRANSLATED_ANSWER_TOKENS)
    if model == MODELS["code"]:
        room = max(budget + 4096, CONTEXT_WINDOW["think"] - _input_and_tools_tokens(body) - 1024)
        want_max = min(want_max, room)
    out = {
        "model": model,
        "messages": messages,
        "stream": bool(body.get("stream")),
        "max_tokens": want_max,
        "thinking": {"type": "enabled", "budget_tokens": budget},
    }
    if atools:
        out["tools"] = atools
    if system:
        out["system"] = "\n\n".join(system)
    for k in ("temperature", "top_p", "top_k", "stop"):
        val = body.get(k)
        if val is None:
            continue
        if k == "stop":
            stops = [s for s in (val if isinstance(val, list) else [val]) if isinstance(s, str) and s]
            if stops:
                out["stop_sequences"] = stops
        else:
            out[k] = val
    return out


def anthropic_to_openai(d, model, max_tool_calls=None):
    text = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
    thinking = "".join(b.get("thinking", "") for b in d.get("content", []) if b.get("type") == "thinking")
    tool_calls, seen_sigs = [], set()
    for b in d.get("content", []):
        if b.get("type") != "tool_use":
            continue
        name = b.get("name") or ""
        raw_args = json.dumps(b.get("input") or {}, ensure_ascii=False)
        sig = _canonical_tool_sig(name, raw_args)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        tool_calls.append({
            "id": b.get("id") or ("call_" + uuid.uuid4().hex[:12]),
            "type": "function",
            "function": {"name": name, "arguments": raw_args},
        })
        if max_tool_calls and len(tool_calls) >= max_tool_calls:
            break
    if not text and not tool_calls and thinking:
        text = thinking.strip()
    msg = {"role": "assistant", "content": text or (None if tool_calls else ""), "reasoning_content": thinking}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    finish = "tool_calls" if tool_calls else FINISH.get(d.get("stop_reason"), "stop")
    u = d.get("usage", {})
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
        "usage": {
            "prompt_tokens": u.get("input_tokens", 0),
            "completion_tokens": u.get("output_tokens", 0),
            "total_tokens": u.get("input_tokens", 0) + u.get("output_tokens", 0),
        },
    }


# ---------------------------------------------------------------- request preparation & planning
def prepare_anthropic(body, tier, model, thinking, budget):
    body["model"] = model
    strip_client_effort(body)
    _merge_system_parts(body, "anthropic")
    if thinking:
        b = budget or 8000
        if int(body.get("max_tokens") or 0) <= b:
            body["max_tokens"] = b + 4096
        body["thinking"] = {"type": "enabled", "budget_tokens": b}
    else:
        b = 0
        body["thinking"] = {"type": "disabled"}
    if model == MODELS["code"] and body.get("max_tokens"):
        floor = (b + 4096) if thinking else 4096
        room = max(floor, CONTEXT_WINDOW["think"] - _input_and_tools_tokens(body) - 1024)
        body["max_tokens"] = min(int(body["max_tokens"]), room)


def prepare_openai(body, tier, model, thinking):
    body["model"] = model
    _merge_system_parts(body, "openai")
    if body.get("stream"):
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
    if has_structured_response_format(body):
        if "reasoning_effort" not in body:
            mt = int(body.get("max_tokens") or body.get("max_completion_tokens") or 0)
            if (0 < mt <= 2048) or not thinking:
                body["reasoning_effort"] = "none"
    elif thinking:
        body.pop("reasoning_effort", None)
    else:
        body["reasoning_effort"] = "none"
    if tier == "3d":
        apply_3d_openai(body)
    elif tier == "screen":
        for k in ("max_tokens", "max_completion_tokens"):
            if k in body:
                body[k] = max(int(body[k] or 0), SCREEN_MIN_MAX_TOKENS)
        body.setdefault("max_tokens", SCREEN_MIN_MAX_TOKENS)
    elif tier == "fast" and thinking and not has_structured_response_format(body):
        for k in ("max_tokens", "max_completion_tokens"):
            if k in body:
                body[k] = max(int(body[k] or 0), GEMMA_THINK_MIN_MAX_TOKENS)
        if "max_tokens" not in body and "max_completion_tokens" not in body:
            body["max_tokens"] = GEMMA_THINK_MIN_MAX_TOKENS
    elif model == MODELS["code"]:
        room = max(4096, CONTEXT_WINDOW["think"] - _input_and_tools_tokens(body) - 1024)
        for k in ("max_tokens", "max_completion_tokens"):
            if body.get(k):
                body[k] = min(int(body[k]), room)
    if model == FLASH_MODEL or (model == MODELS["deep"] and not thinking):
        for k, v in FLASH_SAMPLING.items():
            body.setdefault(k, v)


def readable_upstream_error(raw, model):
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    try:
        j = json.loads(text)
        text = (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else str(j.get("error") or j)
    except ValueError:
        if "<html" in text.lower():
            text = "LM Studio returned an internal error"
    return (
        f"The local model ({model}) could not answer: {text}. The router already retried once; "
        "please send the message again."
    )[:1500]


def fit_context(body, tier, reason, forced=False):
    """Hard context-window guard: requests exceeding smaller tiers' context fall back to a larger tier."""
    if tier not in CONTEXT_WINDOW or tier not in TOO_LONG_FALLBACK:
        return tier, reason
    n = _input_and_tools_tokens(body)
    if n + REPLY_ROOM[tier] <= CONTEXT_WINDOW[tier]:
        return tier, reason
    new = TOO_LONG_FALLBACK[tier]
    return new, f"{reason}; input ~{n} tokens does not fit {tier} ({CONTEXT_WINDOW[tier] // 1024}K), using {new}"


def installed(models, model_id):
    return not models or model_id in models   # if LM Studio cannot be asked, assume yes


def is_loaded(models, model_id):
    return models.get(model_id) == "loaded"


def plan(tier, models, door="anthropic"):
    """tier -> (model_id, thinking, budget or None, note). Falls back when a model is not installed."""
    if tier == "background":   # titles/summaries: whichever chat model is already in memory, no swap
        for m in (MODELS["deep"], MODELS["fast"]):
            if is_loaded(models, m):
                return m, False, None, "uses the model already loaded"
        if door == "openai":
            return MODELS["fast"], False, None, "nothing loaded, using Gemma"
        return MODELS["code"], False, None, "nothing loaded, using Qwen 4"
    if tier in ("code", "think", "deep") and not installed(models, MODELS[tier]):
        return MODELS["fast"], False, None, f"{MODELS['deep']} not installed, using Flash (GPU)"
    if tier in ("3d", "screen", "fast") and not installed(models, MODELS[tier]):
        return MODELS["deep"], tier == "3d", None, f"{MODELS[tier]} not installed, using Qwen 4"
    if tier == "flash" and not installed(models, FLASH_MODEL):
        return MODELS["fast"], False, None, f"{FLASH_MODEL} not installed, using Flash (GPU)"
    spec = TIER_SPECS.get(tier)
    if spec:
        return spec["model"], spec["thinking"], spec["budget"], ""
    return MODELS["code"], False, None, "unknown tier"


# ---------------------------------------------------------------- stateless tool & unified-route helpers
def _is_gui_or_agent_tool(name):
    low = (name or "").lower()
    short = name.split("__")[-1] if name else ""
    return (
        not name
        or name in OWUI_BUILTIN_TOOL_NAMES
        or name in ADVANCED_DECK_TOOLS
        or name in FAMILY_TABLE_TOOLS
        or name in comfy_images.IMAGE_GEN_TOOLS
        or low in AGENT_ONLY_TOOL_NAMES
        or "desktop_use" in low
        or "northcua" in low
        or "playwright" in low
        or low.startswith("browser_")
        or short in northcua_harness.DESKTOP_TOOLS
        or short in northcua_harness.HARNESS_TOOLS
    )


def _extract_tool_desc(name, raw_desc):
    raw_desc = (raw_desc or "").strip()
    return " ".join(raw_desc.splitlines()[0].split())[:140] if raw_desc else KNOWN_TOOL_FALLBACK_DESCS.get(name, name)


def _needs_prior_questions(snip):
    """Scope PRIOR_QUESTIONS strictly to short/elliptical follow-ups so standalone new topics never bleed."""
    if not snip:
        return False
    if len(snip) < 120 or _FOLLOWUP_CUE_RE.search(snip):
        return True
    return len(snip) < 220 and bool(_FOLLOWUP_PRONOUN_RE.search(snip))


def _extract_prior_questions(msgs, last_u_idx, snip):
    if not _needs_prior_questions(snip):
        return ""
    return " / ".join(
        t for t in (
            comfy_images._ATTACHED_FILES_RE.sub("", user_text(m.get("content"))).strip()[:200]
            for m in msgs[:last_u_idx]
            if m.get("role") == "user"
        )
        if t and not OPENWEBUI_TASK.match(t)
    )[-400:]


def _expand_tool_siblings(selected, avail_names):
    out = set(selected) & set(avail_names)
    for grp in TOOL_SIBLING_GROUPS:
        if out & grp:
            out |= (grp & set(avail_names))
    return out


def _brief_for_tools(selected_set):
    for tset, sys_prompt, budget, label, skip_web in KNOWN_TOOL_BRIEFS:
        if selected_set & tset:
            return sys_prompt, budget, label, skip_web
    return GENERIC_CUSTOM_TOOL_SYSTEM, 4096, f"Custom tool ({', '.join(sorted(selected_set))})", True


def _clean_query_noise(q):
    return re.sub(r"\s{2,}", " ", _QUERY_FORMAT_NOISE_RE.sub("", q)).strip(" -:,_")


def _filter_tools(body, entry, keep_fn):
    """Filter body['tools'] in place using keep_fn(name), accumulating entry['tools_dropped'] cleanly."""
    tools = body.get("tools") or []
    if not tools:
        return set()
    kept, kept_names = [], set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        name = (t.get("function") or {}).get("name") or t.get("name") or ""
        if keep_fn(name):
            kept.append(t)
            if name:
                kept_names.add(name)
    dropped = len(tools) - len(kept)
    if dropped:
        entry["tools_dropped"] = entry.get("tools_dropped", 0) + dropped
    if kept:
        body["tools"] = kept
    else:
        body.pop("tools", None)
        body.pop("tool_choice", None)
    return kept_names


def build_unified_route_request(t_names, cat_txt, rec_tup, prior, snip, today_str):
    """Build the 4-key flat-boolean JSON-schema request for the unified 5-way CPU router."""
    tools_prop = (
        {"type": "array", "items": {"type": "string", "enum": t_names}}
        if t_names
        else {"type": "array", "items": {"type": "string"}, "maxItems": 0}
    )
    user_parts = []
    if rec_tup:
        user_parts.append(f"RECENT CHAT TOOLS: {', '.join(rec_tup)}")
    if prior:
        user_parts.append(f"PRIOR_QUESTIONS: {prior}")
    user_parts.append(f"Today: {today_str}")
    user_parts.append(f"REQUEST:\n<<<\n{snip}\n>>>")
    return {
        "temperature": 0,
        "max_tokens": 80,
        "reasoning_effort": "none",
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "unified_route",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "tools": tools_prop,
                        "route": {"type": "string", "enum": ["fast", "deep", "code_quick", "code_chat", "code_opencode"]},
                        "web": {"type": "boolean"},
                        "weather": {"type": "boolean"},
                    },
                    "required": ["tools", "route", "web", "weather"],
                    "additionalProperties": False,
                },
            },
        },
        "messages": [
            {"role": "system", "content": UNIFIED_ROUTER_SYSTEM + "\n\nAVAILABLE CUSTOM TOOLS:\n" + cat_txt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
    }


def postprocess_unified_route(out, txt, snip, msgs, avail_names, t_names, prior, ms, write_query_fn):
    """Normalize unified-router JSON output with deterministic safety guards for tools, coding shape, and recency."""
    valid = set(t_names)
    picked = [t for t in (out.get("tools") or []) if t in valid]
    if picked and (set(picked) & SLIDES_TOOLS) and SLIDES_CODE_EXCLUDE_RE.search(snip):
        picked = [p for p in picked if p not in SLIDES_TOOLS]
    expanded_tools = tuple(sorted(_expand_tool_siblings(picked, avail_names))) if picked else ()

    raw_route = out.get("route")
    route = raw_route if raw_route in ("fast", "deep", "code_quick", "code_chat", "code_opencode") else "fast"
    raw_web = out.get("web")
    if isinstance(raw_web, str):
        weather = raw_web == "weather"
        web = raw_web in ("search", "weather")
    else:
        web = bool(raw_web)
        weather = bool(out.get("weather"))
    place = str(out.get("place") or "").strip()
    query = str(out.get("query") or "").strip()
    if weather:
        web = True

    if expanded_tools:
        route, tier, shape, domain = "deep", "deep", "chat", ""
        if not (set(expanded_tools) & SLIDES_TOOLS):
            web, weather, place, query = False, False, "", ""
        else:
            if web and not weather and not query:
                query = write_query_fn(FLASH_MODEL, snip, prior, for_slides=True) or snip[:120]
            if query:
                query = _clean_query_noise(query)
    else:
        has_pasted_code = any(b.count("\n") >= 4 for b in CODE_FENCE.findall(txt))
        is_3d_sim = bool(THREED_WORDS.search(snip) or SIM_3D_WORDS.search(snip))
        is_math = bool(MATH_PROBLEM_RE.search(snip) or _PROOF_MATH_RE.search(snip))
        is_build = bool(BUILD_REQUEST.search(snip))
        is_sw = bool(SOFTWARE_WORDS.search(snip))
        is_web_cmp = bool(_WEB_COMPARE_RE.search(snip) and not is_build and not CODE_FENCE.search(txt) and not has_code_history(msgs))
        is_live_release = bool(
            not is_build and not CODE_FENCE.search(txt)
            and (web or web_search.STRONG_RECENCY_RE.search(snip) or web_search.LIVE_WORDS.search(snip))
        )
        is_quick_qa = bool(QUICK_HOWTO_QA_RE.search(snip))
        is_single_file = bool(SINGLE_FILE_CHAT_RE.search(snip))
        is_multifile = bool(MULTIFILE_AGENT_RE.search(snip))
        is_html_app = bool(_HTML_WEBAPP_RE.search(snip)) and not is_multifile

        if is_math and not is_build and not CODE_FENCE.search(txt):
            route = "deep"
        elif route == "fast" and (is_sw or is_build) and not is_web_cmp and not is_live_release:
            if len(txt) < 180 and is_quick_qa and not is_build and not has_pasted_code:
                route = "code_quick"
            elif not is_quick_qa:
                route = "code_chat"
        elif route == "deep" and is_build and not is_math and not is_web_cmp:
            route = "code_chat"

        if (is_single_file or has_pasted_code or is_html_app) and route == "code_opencode":
            route = "code_chat"
        elif is_multifile and not is_single_file and not has_pasted_code:
            route = "code_opencode"
        elif is_3d_sim and route == "code_opencode" and not is_multifile:
            route = "code_chat"

        if (
            len(txt) < 180 and "?" in txt and is_quick_qa and not is_math and not has_pasted_code
            and not is_build and not is_multifile and not is_3d_sim and not is_live_release
            and (route in ("code_chat", "code_opencode") or (is_sw and not is_web_cmp))
        ):
            route = "code_quick"
        elif route == "code_quick" and (
            has_pasted_code or len(txt) > 500 or is_3d_sim
            or (is_build and (APP_OR_GAME_NOUNS.search(snip) or is_single_file))
        ):
            route = "code_chat"

        if route in ("code_chat", "code_opencode"):
            web, weather, place, query = False, False, "", ""
        else:
            if not web and not weather and (
                (_CURRENT_OFFICEHOLDER_RE.search(snip) and _CURRENT_MARKER_RE.search(snip))
                or (web_search.STRONG_RECENCY_RE.search(snip) and not is_math)
            ):
                web = True
            if weather and not place:
                place = web_search.extract_weather_place(snip, prior)
            if web and not weather and not query:
                query = write_query_fn(FLASH_MODEL, snip, prior, for_slides=False) or snip[:120]
            if query:
                query = _clean_query_noise(query)

        if route == "code_opencode":
            tier, shape, domain = "code", "opencode", ("3d_sim" if is_3d_sim else "logic_ui")
        elif route == "code_chat":
            tier, shape, domain = "code", "chat", ("3d_sim" if is_3d_sim else "logic_ui")
        elif route == "code_quick":
            tier, shape, domain = "code", "chat", "quick"
        elif route == "deep":
            tier, shape, domain = "deep", "chat", ""
        else:
            route, tier, shape, domain = "fast", "fast", "chat", ""

    return {
        "tools": expanded_tools, "route": route, "tier": tier, "shape": shape, "domain": domain,
        "web": bool(web), "weather": bool(weather), "place": place, "query": query,
        "ms": ms, "source": "unified",
    }


__all__ = [
    "user_text", "has_image", "_strip_b64_images", "estimate_tokens", "_input_and_tools_tokens",
    "has_code_history", "has_tool_history", "tool_names", "has_external_tools",
    "has_structured_response_format", "is_internal_call", "conversation_key", "inject_system",
    "strip_client_effort", "_merge_system_parts", "computer_use_tools",
    "strip_dropped_open_terminal_prompt", "is_coding_request", "needs_coding_brief",
    "apply_3d_openai", "thinking_loops", "_canonical_tool_sig", "_build_usage_stats",
    "openai_to_anthropic", "anthropic_to_openai", "prepare_anthropic", "prepare_openai",
    "readable_upstream_error", "fit_context", "installed", "is_loaded", "plan",
    "_is_gui_or_agent_tool", "_extract_tool_desc", "_needs_prior_questions",
    "_extract_prior_questions", "_expand_tool_siblings", "_brief_for_tools",
    "_clean_query_noise", "_filter_tools", "build_unified_route_request",
    "postprocess_unified_route",
]
