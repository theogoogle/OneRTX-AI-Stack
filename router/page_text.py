"""Shrinks Playwright page snapshots (accessibility YAML) for small local models. Standard library only.

A heavy page (Met Office forecast: 464,000 characters) does not fit NorthCUA's 128K context. Kept: every visible
text and the [ref=...] of elements you can act on (links, buttons, fields...), so clicks still work. Dropped: refs of
plain text, layout-only lines, URLs, cursor/level markers.
"""
import re

ACTIONABLE = frozenset((
    "link", "button", "textbox", "searchbox", "checkbox", "radio", "combobox", "listbox", "option",
    "tab", "menuitem", "switch", "slider", "spinbutton", "treeitem",
))
REF = re.compile(r"\s*\[ref=[^\]]+\]")
NOISE = re.compile(r"\s*\[(cursor=pointer|level=\d+|active|selected|checked=false|expanded=false)\]")
LAYOUT_ONLY = re.compile(r"^-\s*(generic|separator|group|list|listitem|region|navigation|main|banner|contentinfo|"
                         r"article|section|complementary|figure|img|table|rowgroup|row|paragraph|strong|emphasis|"
                         r"time|term|definition|document|presentation|none)\s*:?\s*$")
SNAPSHOT_MARK = re.compile(r"\[ref=[a-z]*\d*e\d+\]")
_ROLE_RE = re.compile(r"-\s*([a-z]+)")
_STRIP_ROLE_RE = re.compile(
    r"^-\s*(generic|paragraph|strong|emphasis|time|term|definition|cell|gridcell|listitem)\s*:\s*"
)

PAGE_LIMIT_LAST = 60000    # characters of the newest page snapshot NorthCUA gets (~17K tokens)
PAGE_LIMIT_OLDER = 6000    # older pages in the same task (the model already acted on them)


def is_snapshot(text):
    return isinstance(text, str) and len(SNAPSHOT_MARK.findall(text[:20000])) >= 20


def compress(text):
    out = []
    for line in text.splitlines():
        body = line.lstrip()
        indent = (len(line) - len(body)) // 2
        if body.startswith("- /url:") or body.startswith("/url:"):
            continue
        role = _ROLE_RE.match(body)
        keep_ref = role and role.group(1) in ACTIONABLE
        if not keep_ref:
            body = REF.sub("", body)
        body = NOISE.sub("", body)
        if LAYOUT_ONLY.match(body):
            continue
        body = _STRIP_ROLE_RE.sub("- ", body)
        out.append(" " * min(indent, 12) + body)
    return "\n".join(out)


def shrink(text, limit):
    """Compressed snapshot, cut in the middle if still over `limit` characters."""
    small = compress(text) if is_snapshot(text) else text
    if len(small) <= limit:
        return small
    head, tail = int(limit * 0.6), int(limit * 0.4)
    tail_part = small[-tail:] if tail else ""
    return (small[:head] + f"\n\n[... {len(small) - head - tail:,} characters of this page left out to fit the model. "
            "Use browser_find with a keyword to read a specific part ...]\n\n" + tail_part)


def shrink_messages(messages, max_chars=24000, keep_recent=2, older_chars=None, shrink_fn=None):
    """Compress and cap tool outputs in `messages` in place; returns total characters saved.

    Handles both OpenAI `role == "tool"` messages and Anthropic `tool_result` content blocks
    (each supporting either a plain string `content` or a list of `{"type": "text", "text": ...}` parts).
    The newest `keep_recent` tool outputs get `max_chars`; earlier tool outputs get `older_chars`
    (defaulting to `min(PAGE_LIMIT_OLDER, max(200, max_chars // 4))` when `max_chars >= 200`).
    """
    if not messages:
        return 0
    targets = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "tool":
            targets.append(m)
        else:
            c = m.get("content")
            if isinstance(c, list):
                for block in c:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        targets.append(block)
    n = len(targets)
    if not n:
        return 0
    fn = shrink_fn or shrink
    if older_chars is None:
        older_limit = min(PAGE_LIMIT_OLDER, max(200, max_chars // 4)) if max_chars >= 200 else max_chars
    else:
        older_limit = older_chars
    recent_start = max(0, n - max(0, int(keep_recent)))
    saved = 0
    for idx, item in enumerate(targets):
        limit = max_chars if idx >= recent_start else older_limit
        threshold = limit // 2
        c = item.get("content")
        if isinstance(c, str) and len(c) > threshold:
            new = fn(c, limit)
            if len(new) < len(c):
                saved += len(c) - len(new)
                item["content"] = new
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "text":
                    txt = part.get("text")
                    if isinstance(txt, str) and len(txt) > threshold:
                        new = fn(txt, limit)
                        if len(new) < len(txt):
                            saved += len(txt) - len(new)
                            part["text"] = new
    return saved
