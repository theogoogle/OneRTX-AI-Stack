"""Friendly names, 1-click dropdown visibility, native Auto -> Open Code dispatch, and UI polish in Open WebUI.

Patches (idempotent; re-applied on every Open WebUI start by AI\\open-webui\\run.ps1):
1. open_webui/utils/agents/discovery.py:
   - Renames Open Terminal agent models to '🧑‍💻 Open Code (Agent)' and '🤖 Claude Code (Agent)' with clear descriptions.
2. open_webui/main.py:
   - Sorts coding agents right below '💻 Coding / Planning' ('think') in /api/models.
   - Auto-resolves the user's default terminal connection in /api/models and /api/chat/completions when terminal_id is
     omitted, so agents are always 1-click selectable without ticking '🛠️ Coding Agents' first.
   - When '💡 Smart' ('auto') is selected in a saved chat, checks 3-hop parent agent session state or asks the local
     router (POST http://127.0.0.1:4000/route-check) and transparently dispatches multi-file / CLI / test-verified
     builds to '🧑‍💻 Open Code (Agent)' with native tool cards, bash approvals, and relabeled message headers.
3. open_webui/utils/tools.py, open_webui/utils/middleware.py & open_webui/tools/builtin.py:
   - Always exposes built-in `generate_image` / `edit_image` in native FC mode when enabled, adds a system hint when
     `+` -> `Image` is toggled on, merges server-side `model.info.meta.toolIds`, and coerces stringified `image_urls`.
4. open_webui/frontend/_app/immutable/chunks & frontend/index.html & static/custom.css:
   - Inline `tok/s · dur` badge + touch-friendly usage popup, `💡 Smart (<Model>)` badge + non-arena guard,
     sibling `custom.css` deployment, and batched `index.html` importmap + stylesheet cache-busting.
"""
import hashlib
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CUSTOM_CSS_FILE = HERE / "custom.css"


def _patch_file(path: Path, fn, label: str) -> bool:
    """Read UTF-8 file preserving CRLF/LF, run `fn(src) -> (new_src, status)`, write only on change."""
    if not path.is_file():
        print(f"{label}: not found, patch skipped")
        return False
    raw = path.read_text(encoding="utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    src = raw.replace("\r\n", "\n")
    new_src, status = fn(src)
    if new_src != src:
        path.write_text(new_src.replace("\n", nl), encoding="utf-8")
        print(f"{label}: {status}")
        return True
    print(f"{label}: {status}")
    return False


def _upsert_anchored_block(src: str, marker: str, anchor: str, block: str) -> tuple[str, str | None]:
    """Insert `block` before unique `anchor`, or replace existing `marker..anchor` block in place."""
    if marker not in src:
        if src.count(anchor) != 1:
            return src, None
        return src.replace(anchor, block + anchor, 1), "inserted"
    start = src.find("\n" + marker)
    if start == -1:
        start = src.find(marker)
    end = src.find(anchor, start) if start != -1 else -1
    if start == -1 or end == -1:
        return src, "ok"
    want = block if src[start] == "\n" else block.lstrip("\n")
    if src[start:end] != want:
        return src[:start] + want + src[end:], "updated"
    return src, "ok"


# ---------------------------------------------------------------------------
# 1. open_webui/utils/agents/discovery.py
# ---------------------------------------------------------------------------
MARKER = "# local patch: friendly agent names"
DISCOVERY_ANCHOR = "\nasync def get_models("
TARGET = "            'name': f'{agent[\"id\"]}/{model[\"id\"]}',\n"
REPLACEMENT = "            'name': _display_name(agent, model),\n"
META_TARGET = "                'meta': {\n                    'capabilities': {\n"
META_REPLACEMENT = (
    "                'meta': {\n"
    "                    'description': AGENT_DESCRIPTIONS.get(agent.get('id')),\n"
    "                    'capabilities': {\n"
)
DESC_LINE = (
    "Autonomous coding agent: edits files in AI\\projects, runs commands & 3D scene tool "
    "(Qwen 4 35B-A3B, 262K ctx, 8K think cap)"
)
HELPER = f'''
{MARKER} (AI\\open-webui\\patch_agent_names.py)
AGENT_DISPLAY_NAMES = {{'opencode': '\U0001f9d1\u200d\U0001f4bb Open Code (Agent)', 'claude-code': '\U0001f916 Claude Code (Agent)'}}
AGENT_DESCRIPTIONS = {{
    'opencode': {DESC_LINE!r},
    'claude-code': {DESC_LINE!r},
}}


def _display_name(agent, model):
    name = AGENT_DISPLAY_NAMES.get(agent.get('id'))
    if not name:
        return f'{{agent["id"]}}/{{model["id"]}}'
    mid = str(model.get('id') or '')
    return name if len(agent.get('models') or []) <= 1 else f'{{name}} ({{mid}})'

'''


def patch_discovery(pkg: Path) -> None:
    def _apply(src: str) -> tuple[str, str]:
        if MARKER not in src:
            if TARGET not in src or src.count(DISCOVERY_ANCHOR) != 1:
                return src, "Open WebUI code changed, patch skipped"
            src = src.replace(TARGET, REPLACEMENT, 1)
            src, _ = _upsert_anchored_block(src, MARKER, DISCOVERY_ANCHOR, HELPER)
            if META_TARGET in src:
                src = src.replace(META_TARGET, META_REPLACEMENT, 1)
            return src, "patched"
        src, st = _upsert_anchored_block(src, MARKER, DISCOVERY_ANCHOR, HELPER)
        updated = st == "updated"
        if META_TARGET in src and "'description': AGENT_DESCRIPTIONS" not in src:
            src = src.replace(META_TARGET, META_REPLACEMENT, 1)
            updated = True
        return src, "updated helper" if updated else "already patched"

    _patch_file(pkg / "utils" / "agents" / "discovery.py", _apply, "discovery.py")


# ---------------------------------------------------------------------------
# 2. open_webui/main.py
# ---------------------------------------------------------------------------
ORDER_MARKER = "# local patch: agent models after Plan"
ORDER_TARGET = (
    "            log.debug('Agent discovery unavailable: %s', type(exc).__name__)\n"
    "    return {'data': models}\n"
)
ORDER_REPLACEMENT = (
    "            log.debug('Agent discovery unavailable: %s', type(exc).__name__)\n"
    f"        {ORDER_MARKER} (AI\\\\open-webui\\\\patch_agent_names.py)\n"
    "        _order = {model_id: i for i, model_id in enumerate(model_order_list or [])}\n"
    "        _after = _order.get('think', _order.get('deep', len(_order)))\n"
    "        _agent_rank = {'opencode': _after + 0.1, 'claude-code': _after + 0.2}\n"
    "        models.sort(\n"
    "            key=lambda model: (\n"
    "                _order.get(model.get('id', ''),\n"
    "                           _agent_rank.get((model.get('agent') or {}).get('provider'), float('inf'))),\n"
    "                (model.get('name', '') or ''),\n"
    "            )\n"
    "        )\n"
    "    return {'data': models}\n"
)

AUTO_HELPER_MARKER = "# local patch: smart auto -> opencode + 1-click agents"
AUTO_HELPER_ANCHOR = "\n@app.get('/api/models')\n"
AUTO_HELPER_BLOCK = f"\n{AUTO_HELPER_MARKER} (AI\\open-webui\\patch_agent_names.py)\n" + '''async def _default_terminal_id_for_user(user):
    try:
        from open_webui.models.users import UserModel
        from open_webui.utils.tether import get_terminal_connections
        u = user if isinstance(user, UserModel) else UserModel(**user)
        conns = await get_terminal_connections(u)
        return next((c.get('id') for c in (conns or []) if c.get('enabled', True) and c.get('id')), None)
    except Exception:
        return None


def _router_route_check_sync(messages, tool_ids=None, features=None):
    import http.client
    import json as _json
    conn = http.client.HTTPConnection('127.0.0.1', 4000, timeout=35)
    try:
        payload = {
            'messages': messages or [],
            'tool_ids': list(tool_ids or []),
            'features': features if isinstance(features, dict) else {},
        }
        conn.request(
            'POST',
            '/route-check',
            _json.dumps(payload).encode('utf-8'),
            {'Content-Type': 'application/json'},
        )
        resp = conn.getresponse()
        raw = resp.read()
        return _json.loads(raw) if resp.status == 200 else {}
    except Exception:
        return {}
    finally:
        conn.close()


async def _prepare_agent_or_auto_dispatch(request, user, form_data, model_id, requested_directory):
    import asyncio as _asyncio
    from urllib.parse import unquote as _unquote
    if isinstance(model_id, str) and model_id.startswith('agent:'):
        parts = model_id.split(':', 3)
        if len(parts) == 4 and not form_data.get('terminal_id'):
            form_data['terminal_id'] = _unquote(parts[1])
        return model_id
    if model_id != 'auto':
        return model_id
    if (
        not form_data.get('session_id')
        or getattr(request.state, 'internal', False)
        or form_data.get('automation_id')
        or form_data.get('regeneration_message_id')
        or form_data.get('assistant_message_id')
    ):
        return model_id
    mids = form_data.get('message_ids')
    if isinstance(mids, (list, dict)) and len(mids) != 1:
        return model_id
    cid = form_data.get('chat_id')
    is_new = 'parent_id' in form_data and form_data['parent_id'] is None and not cid
    if not is_new and (not is_saved_chat_id(cid) or is_temporary_chat_id(cid)):
        return model_id
    try:
        from open_webui.utils.agents.discovery import get_models as get_agent_models
        from open_webui.utils.auth import decode_token as _decode_token
        _features = form_data.get('features') if isinstance(form_data.get('features'), dict) else {}
        _raw_tids = form_data.get('tool_ids')
        _req_tids = [str(t) for t in _raw_tids if t] if isinstance(_raw_tids, (list, tuple, set)) else []
        _app_state = getattr(getattr(request, 'app', None), 'state', None)
        _models_map = getattr(_app_state, 'MODELS', None) if _app_state is not None else None
        _mobj = _models_map.get(model_id) if hasattr(_models_map, 'get') else None
        _minfo = _mobj.get('info') if isinstance(_mobj, dict) else getattr(_mobj, 'info', None)
        _mmeta = (_minfo.get('meta') if isinstance(_minfo, dict) else getattr(_minfo, 'meta', None)) or {}
        _raw_mtids = _mmeta.get('toolIds') if isinstance(_mmeta, dict) else getattr(_mmeta, 'toolIds', None)
        _model_tids = [str(t) for t in _raw_mtids if t] if isinstance(_raw_mtids, (list, tuple, set)) else []
        _merged_tids = list(dict.fromkeys([*_req_tids, *_model_tids]))
        if _features.get('image_generation') or any(
            t in ('advanced_deck', 'family_table') or t.startswith('server:')
            for t in _merged_tids
        ):
            return model_id
        tid = form_data.get('terminal_id')
        want_opencode = False
        resume_model = None
        if not is_new and cid:
            umsg = form_data.get('user_message') or form_data.get('parent_message') or {}
            pid = umsg.get('parentId') or form_data.get('parent_id')
            for _ in range(3):
                if not pid:
                    break
                prev_msg = await Chats.get_message_by_id_and_message_id(cid, pid)
                if not prev_msg:
                    break
                tok = ((prev_msg or {}).get('meta') or {}).get('agent')
                dec = _decode_token(tok) if isinstance(tok, str) else None
                if dec and (dec.get('typ') == 'agent_session' or dec.get('purpose') == 'terminal-agent'):
                    if dec.get('provider') == 'opencode':
                        want_opencode = True
                        tid = dec.get('terminal_id') or tid
                        resume_model = dec.get('model')
                        break
                    else:
                        return model_id
                pid = prev_msg.get('parentId')
        if not want_opencode:
            rc = await _asyncio.to_thread(
                _router_route_check_sync,
                form_data.get('messages') or [],
                _merged_tids,
                _features,
            )
            want_opencode = rc.get('dispatch') == 'opencode'
        if not want_opencode:
            return model_id
        if not tid:
            tid = await _default_terminal_id_for_user(user)
        if not tid:
            return model_id
        probe = {**form_data, 'terminal_id': tid}
        cands = await get_agent_models(request, user, probe, provider='opencode', cwd=requested_directory)
        chosen = (
            next((c for c in cands if (c.get('agent') or {}).get('model') == resume_model), None)
            if resume_model
            else None
        ) or next(
            (c for c in cands if 'local-think' in str((c.get('agent') or {}).get('model') or '')),
            None,
        ) or (cands[0] if cands else None)
        if not chosen:
            return model_id
        new_id = chosen['id']
        form_data['terminal_id'] = tid
        form_data['model'] = new_id
        request.state.model_id = new_id
        if isinstance(mids, list) and len(mids) == 1 and isinstance(mids[0], dict):
            mids[0]['model_id'] = new_id
        elif isinstance(mids, dict) and len(mids) == 1:
            only_val = next(iter(mids.values()))
            form_data['message_ids'] = [{'model_id': new_id, 'message_id': only_val}]
        return new_id
    except Exception as exc:
        log.debug('Smart auto -> opencode dispatch skipped: %s', exc)
        return model_id
'''

MODELS_TID_MARKER = "# local patch: 1-click agent dropdown without ticking terminal first"
MODELS_TID_TARGET = (
    "    if terminal_id:\n"
    "        from open_webui.utils.agents.discovery import get_models as get_agent_models\n"
)
MODELS_TID_REPLACEMENT = (
    f"    {MODELS_TID_MARKER}\n"
    "    if not terminal_id:\n"
    "        terminal_id = await _default_terminal_id_for_user(user)\n"
    + MODELS_TID_TARGET
)

CHAT_DISPATCH_MARKER = "# local patch: auto -> opencode dispatch & 1-click agent terminal_id"
CHAT_DISPATCH_TARGET = (
    "    agent_model = None\n"
    "    if isinstance(model_id, str) and model_id.startswith('agent:'):\n"
)
CHAT_DISPATCH_REPLACEMENT = (
    f"    {CHAT_DISPATCH_MARKER}\n"
    "    model_id = await _prepare_agent_or_auto_dispatch(request, user, form_data, model_id, requested_directory)\n"
    + CHAT_DISPATCH_TARGET
)

UPSERT_MODEL_TARGET = "                        **({'modelName': agent_model['name']} if agent_model else {}),\n"
UPSERT_MODEL_REPLACEMENT = (
    "                        **({'model': target_model_id, 'modelName': agent_model['name']} if agent_model else {}),\n"
)


def patch_main(pkg: Path) -> None:
    def _apply(src: str) -> tuple[str, str]:
        changed = []
        if ORDER_MARKER not in src:
            if src.count(ORDER_TARGET) == 1 and "model_order_list = await Config.get('ui.model_order_list')" in src:
                src = src.replace(ORDER_TARGET, ORDER_REPLACEMENT, 1)
                changed.append("order")
            else:
                print("agent order: Open WebUI code changed, patch skipped")

        src, st = _upsert_anchored_block(src, AUTO_HELPER_MARKER, AUTO_HELPER_ANCHOR, AUTO_HELPER_BLOCK)
        if st == "inserted":
            changed.append("auto-helper")
        elif st == "updated":
            changed.append("auto-helper-updated")
        elif st is None:
            print("auto helper: anchor not found, patch skipped")

        for marker, target, rep, name in (
            (MODELS_TID_MARKER, MODELS_TID_TARGET, MODELS_TID_REPLACEMENT, "1-click-models"),
            (CHAT_DISPATCH_MARKER, CHAT_DISPATCH_TARGET, CHAT_DISPATCH_REPLACEMENT, "auto-dispatch"),
        ):
            if marker not in src and AUTO_HELPER_MARKER in src:
                if src.count(target) == 1:
                    src = src.replace(target, rep, 1)
                    changed.append(name)
                else:
                    print(f"{name}: target not found, patch skipped")

        if UPSERT_MODEL_REPLACEMENT not in src and src.count(UPSERT_MODEL_TARGET) == 1:
            src = src.replace(UPSERT_MODEL_TARGET, UPSERT_MODEL_REPLACEMENT, 1)
            changed.append("message-model-sync")

        return src, f"patched ({', '.join(changed)})" if changed else "already patched"

    _patch_file(pkg / "main.py", _apply, "main.py")


# ---------------------------------------------------------------------------
# 3. open_webui/utils/tools.py, utils/middleware.py, tools/builtin.py
# ---------------------------------------------------------------------------
IMG_TOOLS_MARKER = "# local patch: expose generate_image without clicking + -> Image"
IMG_TOOLS_TARGET = (
    "    if (\n"
    "        is_builtin_tool_enabled('image_generation')\n"
    "        and config.get('image_generation.enable')\n"
    "        and get_model_capability('image_generation')\n"
    "        and features.get('image_generation')\n"
    "        and await has_user_permission('image_generation')\n"
    "    ):\n"
    "        builtin_functions.append(generate_image)\n"
    "    if (\n"
    "        is_builtin_tool_enabled('image_generation')\n"
    "        and config.get('images.edit.enable')\n"
    "        and get_model_capability('image_generation')\n"
    "        and features.get('image_generation')\n"
    "        and await has_user_permission('image_generation')\n"
    "    ):\n"
    "        builtin_functions.append(edit_image)\n"
)
IMG_TOOLS_REPLACEMENT = (
    f"    {IMG_TOOLS_MARKER} (AI\\\\open-webui\\\\patch_agent_names.py)\n"
    + IMG_TOOLS_TARGET.replace("        and features.get('image_generation')\n", "")
)

IMG_MW_MARKER = "# local patch: hint native FC model when + -> Image switch is on"
IMG_MW_TARGET = (
    "                # Skip forced image generation when native FC is enabled - model can use generate_image tool\n"
    "                if metadata.get('params', {}).get('function_calling') == 'legacy':\n"
    "                    form_data = await chat_image_generation_handler(request, form_data, extra_params, user)\n"
)
IMG_MW_REPLACEMENT = IMG_MW_TARGET + (
    "                else:\n"
    f"                    {IMG_MW_MARKER} (AI\\\\open-webui\\\\patch_agent_names.py)\n"
    "                    form_data['messages'] = add_or_update_system_message(\n"
    "                        'Image Generation mode is enabled for this message: call `generate_image` '\n"
    "                        '(or `edit_image` when modifying an image) to fulfill visual prompts.',\n"
    "                        form_data['messages'],\n"
    "                    )\n"
)

MODEL_TIDS_MW_MARKER = "# local patch: merge server-side model default toolIds"
MODEL_TIDS_MW_TARGET = (
    "    form_data['messages'] = set_tool_approval_prompt(form_data['messages'])\n"
    "    tool_ids = form_data.pop('tool_ids', None)\n"
)
MODEL_TIDS_MW_REPLACEMENT = MODEL_TIDS_MW_TARGET + (
    f"    {MODEL_TIDS_MW_MARKER} (AI\\\\open-webui\\\\patch_agent_names.py)\n"
    "    if payload_tools is None:\n"
    "        _model_tids = ((model.get('info') or {}).get('meta') or {}).get('toolIds') or []\n"
    "        if _model_tids:\n"
    "            tool_ids = list(dict.fromkeys([*(tool_ids or []), *_model_tids]))\n"
)

EDIT_IMG_URLS_MARKER = "# local patch: coerce stringified image_urls in edit_image"
EDIT_IMG_URLS_ANCHOR = "\nasync def edit_image(\n"
EDIT_IMG_URLS_TARGET = "        resolved_images = []\n        for url in image_urls:\n"
EDIT_IMG_URLS_REPLACEMENT = (
    f"        {EDIT_IMG_URLS_MARKER} (AI/open-webui/patch_agent_names.py)\n"
    "        image_urls = _coerce_edit_image_urls(image_urls)\n"
    + EDIT_IMG_URLS_TARGET
)


def _coerce_edit_image_urls(image_urls):
    """Normalize list[str], stringified JSON/Python lists, nested strings, or a bare URL string to list[str]."""
    import ast
    import json

    out = []
    stack = [image_urls]
    steps = 0
    while stack and steps < 64:
        steps += 1
        item = stack.pop(0)
        if item is None:
            continue
        if isinstance(item, (list, tuple)):
            stack[0:0] = list(item)
            continue
        s = str(item).strip()
        if not s:
            continue
        parsed = None
        if s[0] in '[{"\'(' or s.lower() == "null":
            for loader in (json.loads, ast.literal_eval):
                try:
                    cand = loader(s)
                except Exception:
                    continue
                if isinstance(cand, (list, tuple, str)) and cand != s:
                    parsed = cand
                    break
        if parsed is not None:
            stack.insert(0, parsed)
            continue
        cleaned = s.strip().strip('"\'').strip()
        if cleaned:
            out.append(cleaned)
    return out


def patch_image_tools(pkg: Path) -> None:
    def _apply_tools(src: str) -> tuple[str, str]:
        if IMG_TOOLS_MARKER in src:
            return src, "already patched"
        if src.count(IMG_TOOLS_TARGET) == 1:
            return src.replace(IMG_TOOLS_TARGET, IMG_TOOLS_REPLACEMENT, 1), "patched (always expose generate_image/edit_image)"
        return src, "target not found, patch skipped"

    def _apply_middleware(src: str) -> tuple[str, str]:
        changed = []
        for marker, target, rep, desc in (
            (IMG_MW_MARKER, IMG_MW_TARGET, IMG_MW_REPLACEMENT, "Image switch hint for native FC"),
            (MODEL_TIDS_MW_MARKER, MODEL_TIDS_MW_TARGET, MODEL_TIDS_MW_REPLACEMENT, "merge server-side model toolIds"),
        ):
            if marker not in src:
                if src.count(target) == 1:
                    src = src.replace(target, rep, 1)
                    changed.append(desc)
                else:
                    print(f"middleware.py: {desc} target not found, patch skipped")
        return src, f"patched ({', '.join(changed)})" if changed else "already patched"

    def _apply_builtin(src: str) -> tuple[str, str]:
        if EDIT_IMG_URLS_MARKER in src:
            return src, "already patched"
        if src.count(EDIT_IMG_URLS_ANCHOR) == 1 and src.count(EDIT_IMG_URLS_TARGET) == 1:
            helper_src = inspect.getsource(_coerce_edit_image_urls).rstrip() + "\n\n\n"
            src = src.replace(EDIT_IMG_URLS_ANCHOR, "\n" + helper_src + "async def edit_image(\n", 1)
            src = src.replace(EDIT_IMG_URLS_TARGET, EDIT_IMG_URLS_REPLACEMENT, 1)
            return src, "patched (coerce stringified image_urls in edit_image)"
        return src, "target not found, patch skipped"

    _patch_file(pkg / "utils" / "tools.py", _apply_tools, "tools.py")
    _patch_file(pkg / "utils" / "middleware.py", _apply_middleware, "middleware.py")
    _patch_file(pkg / "tools" / "builtin.py", _apply_builtin, "builtin.py")


# ---------------------------------------------------------------------------
# 4. Frontend chunks, custom.css & single-pass batched index.html update
# ---------------------------------------------------------------------------
_ID = r"[A-Za-z_$][\w$]*"
IMPORTMAP_MARKER = "<!-- local patch: inline tok/s badge importmap -->"
USAGE_BADGE_MARKER = "/* local patch: inline tok/s badge */"
SMART_LABEL_MARKER = "/* local patch: smart model badge v2 */"
SMART_LABEL_END = "/* end smart model badge */"
SMART_ARENA_MARKER = "/* local patch: smart selected_model_id */"

USAGE_BADGE_RE = re.compile(
    rf'allowHTML:!0,placement:"bottom",children:\((?P<p1>{_ID}),(?P<p2>{_ID})\)=>{{var (?P<el>{_ID})=(?P<clone>{_ID})\(\);'
    rf'(?P<eff>{_ID})\((?P<arg>{_ID})=>{{(?P<attr>{_ID})\((?P=el),"aria-label",(?P=arg)\),'
    rf'(?P=attr)\((?P=el),"aria-describedby",`usage-\${{(?P<get>{_ID})\((?P<msg>{_ID})\),(?P<thunk>{_ID})\(\(\)=>(?P=get)\((?P=msg)\)\.id\)\?\?""}}`\),'
    rf'(?P<cls>{_ID})\((?P=el),1,` \${{(?P<untrack>{_ID})\((?P<mob>{_ID})\(\)\),(?P<cfg>{_ID})\(\),(?P=thunk)\(\(\)=>(?P=mob)\(\)\|\|\((?P=cfg)\(\)\?\.highContrastMode\?\?!1\)\?"visible":"hover-reveal"\)\?\?""}} '
    rf'inline-flex size-7 shrink-0 items-center justify-center p-1\.5 hover:bg-black/5 dark:hover:bg-white/5 '
    rf'rounded-lg dark:hover:text-gray-400 hover:text-gray-600 transition whitespace-pre-wrap`\),'
    rf'(?P=attr)\((?P=el),"id",`info-\${{(?P=get)\((?P=msg)\),(?P=thunk)\(\(\)=>(?P=get)\((?P=msg)\)\.id\)\?\?""}}`\)}},\[(?P<arr>\(\)=>\((?P<i18n>{_ID})\(\),(?P=thunk)\()'
)
DERIVED_RE = re.compile(rf"let {_ID}=({_ID})\(\(\)=>\(")
SMART_LABEL_RE = re.compile(
    rf'(?P<eff>{_ID})\(\(\)=>\((?P<models>{_ID})\(\),(?P<get>{_ID})\((?P<msg>{_ID})\)\),'
    rf'\(\)=>{{(?P<set>{_ID})\((?P<mvar>{_ID}),(?P=models)\(\)\.find\((?P<it>{_ID})=>(?P=it)\.id===(?P=get)\((?P=msg)\)\.model\)\)}}\),'
    rf'(?P=eff)\(\(\)=>\((?P=get)\((?P=mvar)\),(?P<i18n>{_ID})\(\),(?P=get)\((?P=msg)\)\),'
    rf'\(\)=>{{(?P=set)\((?P<nvar>{_ID}),(?P=get)\((?P=mvar)\)\?(?P<loc>{_ID})\((?P=get)\((?P=mvar)\),(?P=i18n)\(\)\.language\):'
    rf'(?P=get)\((?P=msg)\)\.modelName\|\|(?P=get)\((?P=msg)\)\.model\)}}\)'
)
SMART_LABEL_V2_RE = re.compile(
    re.escape(SMART_LABEL_MARKER)
    + rf'(?P<eff>{_ID})\(\(\)=>\((?P<models>{_ID})\(\),(?P<get>{_ID})\((?P<msg>{_ID})\)\),'
    + rf'\(\)=>{{const _m=(?P=get)\((?P=msg)\),_auto=_m\.model==="auto"\|\|_m\.model==="local-auto",'
    + rf'_tid=_auto&&_m\.selectedModelId\?_m\.selectedModelId:_m\.model;'
    + rf'(?P<set>{_ID})\((?P<mvar>{_ID}),(?P=models)\(\)\.find\((?P<it>{_ID})=>(?P=it)\.id===_tid\)\|\|'
    + rf'(?P=models)\(\)\.find\((?P=it)=>(?P=it)\.id===_m\.model\)\)}}\),'
    + rf'(?P=eff)\(\(\)=>\((?P=get)\((?P=mvar)\),(?P<i18n>{_ID})\(\),(?P=get)\((?P=msg)\)\),'
    + rf'\(\)=>{{.*?'
    + rf'(?P=set)\((?P<nvar>{_ID}),(?P=get)\((?P=mvar)\)\?(?P<loc>{_ID})\((?P=get)\((?P=mvar)\),(?P=i18n)\(\)\.language\):_m\.modelName\|\|_m\.model\)}}\)'
    + re.escape(SMART_LABEL_END),
    re.S,
)
SMART_ARENA_RE = re.compile(rf'(?P<sel>{_ID})&&\((?P<msg>{_ID})\.selectedModelId=(?P=sel),(?P=msg)\.arena=!0\)')
IMPORTMAP_BLOCK_RE = re.compile(re.escape(IMPORTMAP_MARKER) + r'\n\s*<script type="importmap">(.*?)</script>', re.S)


def _render_usage_badge_replacement(m, derived_fn: str) -> str:
    g = m.groupdict()
    return (
        f'allowHTML:!0,placement:"bottom",tippyOptions:{{trigger:"mouseenter focusin click",onShow:()=>{{}}}},'
        f'children:({g["p1"]},{g["p2"]})=>{{{USAGE_BADGE_MARKER}'
        f'var {g["el"]}={g["clone"]}(),_sp=document.createElement("span");'
        f'_sp.style.cssText="font-size:11px;line-height:1;letter-spacing:-0.01em;opacity:0.85";'
        f'{g["el"]}.appendChild(_sp);'
        f'let _bdg={derived_fn}(()=>({g["get"]}({g["msg"]}),{g["thunk"]}(()=>{{'
        f'const u={g["get"]}({g["msg"]})?.usage;'
        f'if(!u||typeof u!=="object")return"";'
        f'const tps=Number(u["response_token/s"]??u.tokens_per_second??0),'
        f'gs=Number(u.generation_time_s??0),'
        f'otk=Number(u.completion_tokens??u.output_tokens??0);'
        f'if(tps>0){{'
        f'const rs=Math.round(gs),'
        f'dur=gs>=60?`${{Math.floor(rs/60)}}m${{String(rs%60).padStart(2,"0")}}s`:gs>0?`${{gs.toFixed(1)}}s`:"";'
        f'return dur?`${{tps.toFixed(1)}} tok/s \u00b7 ${{dur}}`:`${{tps.toFixed(1)}} tok/s`;'
        f'}}'
        f'if(otk>0)return otk>=1e3?`${{(otk/1e3).toFixed(1)}}k tok`:`${{Math.round(otk)}} tok`;'
        f'return"";'
        f'}})));'
        f'{g["eff"]}({g["arg"]}=>{{'
        f'const _bt={g["get"]}(_bdg);'
        f'_sp.textContent=_bt;'
        f'_sp.style.display=_bt?"inline":"none";'
        f'{g["attr"]}({g["el"]},"aria-label",_bt?`${{{g["arg"]}}}: ${{_bt}}`:{g["arg"]}),'
        f'{g["attr"]}({g["el"]},"aria-describedby",`usage-${{{g["get"]}({g["msg"]}),{g["thunk"]}(()=>{g["get"]}({g["msg"]}).id)??""}}`),'
        f'{g["cls"]}({g["el"]},1,` ${{_bt?"visible":({g["untrack"]}({g["mob"]}()),{g["cfg"]}(),{g["thunk"]}(()=>{g["mob"]}()||({g["cfg"]}()?.highContrastMode??!1)?"visible":"hover-reveal")??"")}} '
        f'inline-flex ${{_bt?"h-7 px-2 gap-1 font-mono":"size-7 p-1.5"}} shrink-0 items-center justify-center '
        f'hover:bg-black/5 dark:hover:bg-white/5 rounded-lg dark:hover:text-gray-400 hover:text-gray-600 '
        f'transition whitespace-pre-wrap`),'
        f'{g["attr"]}({g["el"]},"id",`info-${{{g["get"]}({g["msg"]}),{g["thunk"]}(()=>{g["get"]}({g["msg"]}).id)??""}}`)}},[{g["arr"]}'
    )


def _render_smart_label_replacement(m) -> str:
    g = m.groupdict()
    return (
        f'{SMART_LABEL_MARKER}{g["eff"]}(()=>({g["models"]}(),{g["get"]}({g["msg"]})),()=>{{'
        f'const _m={g["get"]}({g["msg"]}),'
        f'_auto=_m.model==="auto"||_m.model==="local-auto",'
        f'_tid=_auto&&_m.selectedModelId?_m.selectedModelId:_m.model;'
        f'{g["set"]}({g["mvar"]},{g["models"]}().find({g["it"]}=>{g["it"]}.id===_tid)||{g["models"]}().find({g["it"]}=>{g["it"]}.id===_m.model))'
        f'}}),'
        f'{g["eff"]}(()=>({g["get"]}({g["mvar"]}),{g["i18n"]}(),{g["get"]}({g["msg"]})),()=>{{'
        f'const _m={g["get"]}({g["msg"]}),'
        f'_auto=_m.model==="auto"||_m.model==="local-auto",'
        f'_simple={{fast:"Gemma 4",code:"Qwen 4",think:"Qwen 4",'
        f'deep:"Qwen 4",pro:"Qwen 4",qwen4:"Qwen 4","warm-qwen4":"Qwen 4","3d":"Qwen 3.5 3D Coder","3d-coder":"Qwen 3.5 3D Coder",'
        f'voice:"Qwen 3 TTS",podcast:"Qwen 3 TTS",flash:"Qwen 3.5 4B",screen:"NorthCUA"}};'
        f'if(_auto&&_m.selectedModelId){{'
        f'const _sid=_m.selectedModelId,_lbl=_simple[_sid]||_sid;'
        f'{g["set"]}({g["nvar"]},`\U0001f4a1 Smart (${{_lbl}})`);return'
        f'}}'
        f'{g["set"]}({g["nvar"]},{g["get"]}({g["mvar"]})?{g["loc"]}({g["get"]}({g["mvar"]}),{g["i18n"]}().language):_m.modelName||_m.model)'
        f'}}){SMART_LABEL_END}'
    )


def patch_custom_css(pkg: Path) -> str | None:
    """Deploy sibling `custom.css` into Open WebUI static dirs and return its 8-char sha256 version."""
    if not CUSTOM_CSS_FILE.is_file():
        print(f"custom.css: source missing ({CUSTOM_CSS_FILE}), skipped")
        return None
    css_text = CUSTOM_CSS_FILE.read_text(encoding="utf-8").replace("\r\n", "\n")
    css_targets = [
        p for p in (pkg / "static" / "custom.css", pkg / "frontend" / "static" / "custom.css")
        if p.parent.is_dir()
    ]
    if not css_targets:
        print("custom.css: static folder not found, skipped")
        return None
    for css_path in css_targets:
        cur = css_path.read_text(encoding="utf-8").replace("\r\n", "\n") if css_path.is_file() else ""
        if cur != css_text:
            css_path.write_text(css_text, encoding="utf-8", newline="\n")
            print(f"{css_path.relative_to(pkg)}: updated (editorial photos + seamless #0d0d0d wallpaper fade)")
        else:
            print(f"{css_path.relative_to(pkg)}: already up to date")
    return hashlib.sha256(css_text.encode("utf-8")).hexdigest()[:8]


def patch_frontend(pkg: Path) -> None:
    """Single-pass frontend chunk patcher (O(1) importmap probe on warm boots) + batched index.html update."""
    idx_path = pkg / "frontend" / "index.html"
    chunks_dir = pkg / "frontend" / "_app" / "immutable" / "chunks"

    idx_raw = idx_path.read_text(encoding="utf-8") if idx_path.is_file() else None
    idx_nl = ("\r\n" if "\r\n" in idx_raw else "\n") if idx_raw is not None else "\n"
    idx_src = idx_raw.replace("\r\n", "\n") if idx_raw is not None else None

    existing_imports: dict[str, str] = {}
    if idx_src is not None:
        m_imp = IMPORTMAP_BLOCK_RE.search(idx_src)
        if m_imp:
            try:
                existing_imports = dict((json.loads(m_imp.group(1)) or {}).get("imports") or {})
            except Exception:
                existing_imports = {}

    usage_done = lbl_done = arena_done = False
    matched_hashes: dict[str, str] = {}

    def _process_chunk(chunk: Path) -> None:
        nonlocal usage_done, lbl_done, arena_done
        raw_bytes = chunk.read_bytes()
        src = raw_bytes.decode("utf-8").replace("\r\n", "\n")
        changed = touched = False

        if not usage_done:
            if USAGE_BADGE_MARKER in src:
                usage_done = touched = True
                print(f"{chunk.name}: already patched (inline tok/s badge)")
            elif 'allowHTML:!0,placement:"bottom",children:(' in src:
                ms = list(USAGE_BADGE_RE.finditer(src))
                if len(ms) == 1:
                    m = ms[0]
                    dm = DERIVED_RE.search(src, m.end(), m.end() + 500) or DERIVED_RE.search(src, max(0, m.start() - 500), m.start())
                    usage_done = True
                    if dm:
                        src = src[:m.start()] + _render_usage_badge_replacement(m, dm.group(1)) + src[m.end():]
                        changed = touched = True
                        print(f"{chunk.name}: patched (inline tok/s badge)")
                    else:
                        print(f"{chunk.name}: derived helper not found near usage badge, patch skipped")

        if not lbl_done:
            if SMART_LABEL_MARKER in src:
                lbl_done = touched = True
                start = src.find(SMART_LABEL_MARKER)
                end_idx = src.find(SMART_LABEL_END, start)
                if end_idx != -1:
                    end = end_idx + len(SMART_LABEL_END)
                    existing = src[start:end]
                    vm = SMART_LABEL_V2_RE.fullmatch(existing)
                    if vm:
                        rendered = _render_smart_label_replacement(vm)
                        if rendered != existing:
                            src = src[:start] + rendered + src[end:]
                            changed = True
                            print(f"{chunk.name}: updated v2 (💡 Smart (<Model>) badge)")
            elif ".modelName||" in src:
                ms = list(SMART_LABEL_RE.finditer(src))
                if len(ms) == 1:
                    m = ms[0]
                    src = src[:m.start()] + _render_smart_label_replacement(m) + src[m.end():]
                    changed = touched = lbl_done = True
                    print(f"{chunk.name}: patched (💡 Smart (<Model>) badge)")

        if not arena_done:
            if SMART_ARENA_MARKER in src:
                arena_done = touched = True
            elif ".selectedModelId=" in src:
                ams = list(SMART_ARENA_RE.finditer(src))
                if len(ams) == 1:
                    am = ams[0]
                    g = am.groupdict()
                    rep = (
                        f'{SMART_ARENA_MARKER}{g["sel"]}&&('
                        f'{g["msg"]}.selectedModelId={g["sel"]},'
                        f'{g["msg"]}.model!=="auto"&&{g["msg"]}.model!=="local-auto"&&({g["msg"]}.arena=!0))'
                    )
                    src = src[:am.start()] + rep + src[am.end():]
                    changed = touched = arena_done = True
                    print(f"{chunk.name}: patched (smart selected_model_id non-arena guard)")

        if changed:
            chunk.write_text(src, encoding="utf-8")
            raw_bytes = chunk.read_bytes()
        if touched:
            matched_hashes[chunk.name] = hashlib.sha256(raw_bytes).hexdigest()[:8]

    if not chunks_dir.is_dir():
        print("frontend chunks: directory not found, patch skipped")
    else:
        seen: set[str] = set()
        for key in existing_imports:
            if isinstance(key, str) and key.startswith("/_app/immutable/chunks/"):
                cand = chunks_dir / key.rsplit("/", 1)[-1]
                if cand.is_file() and cand.name not in seen:
                    seen.add(cand.name)
                    _process_chunk(cand)
                    if usage_done and lbl_done and arena_done:
                        break
        if not (usage_done and lbl_done and arena_done):
            for chunk in sorted(chunks_dir.glob("*.js")):
                if chunk.name in seen or not chunk.is_file():
                    continue
                _process_chunk(chunk)
                if usage_done and lbl_done and arena_done:
                    break
        if not usage_done:
            print("frontend chunks: usage badge target not found, patch skipped")
        if not lbl_done:
            print("frontend chunks: smart model badge target not found, patch skipped")
        if not arena_done:
            print("frontend chunks: smart selected_model_id guard target not found, patch skipped")

    css_ver = patch_custom_css(pkg)

    if idx_src is None:
        print("index.html: not found, importmap/custom.css skipped")
        return

    new_idx = idx_src
    idx_changes = []
    if matched_hashes:
        imports_map = {
            k: v for k, v in existing_imports.items()
            if isinstance(k, str)
            and k.startswith("/_app/immutable/chunks/")
            and (chunks_dir / k.rsplit("/", 1)[-1]).is_file()
        }
        for name, ver in matched_hashes.items():
            key = f"/_app/immutable/chunks/{name}"
            imports_map[key] = f"{key}?v={ver}"
        payload = json.dumps({"imports": dict(sorted(imports_map.items()))}, separators=(",", ":"))
        tag = f'{IMPORTMAP_MARKER}\n\t\t<script type="importmap">{payload}</script>'
        if IMPORTMAP_MARKER in new_idx:
            cand = IMPORTMAP_BLOCK_RE.sub(lambda _: tag, new_idx, count=1)
            if cand != new_idx:
                new_idx = cand
                idx_changes.append("importmap")
        else:
            anchor = '<meta charset="utf-8" />'
            if anchor in new_idx:
                new_idx = new_idx.replace(anchor, f"{anchor}\n\t\t{tag}", 1)
                idx_changes.append("importmap")
            else:
                print("index.html: <meta charset> anchor not found, importmap skipped")

    if css_ver:
        cand = re.sub(
            r'href="/static/custom\.css(?:\?v=[0-9a-f]+)?"',
            lambda _: f'href="/static/custom.css?v={css_ver}"',
            new_idx,
            count=1,
        )
        if cand != new_idx:
            new_idx = cand
            idx_changes.append(f"custom.css?v={css_ver}")

    if new_idx != idx_src:
        idx_path.write_text(new_idx.replace("\n", idx_nl), encoding="utf-8")
        print(f"index.html: updated ({', '.join(idx_changes)})")
    else:
        print("index.html: already up to date")


def main() -> int:
    spec = importlib.util.find_spec("open_webui")
    if not spec or not spec.submodule_search_locations:
        print("open_webui not found in this Python environment")
        return 1
    pkg = Path(list(spec.submodule_search_locations)[0])
    patch_main(pkg)
    patch_discovery(pkg)
    patch_image_tools(pkg)
    patch_frontend(pkg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
