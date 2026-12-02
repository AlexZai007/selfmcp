"""Exposed tool names (ARCH §3.6 "Names").

Rules: ``^[a-zA-Z0-9_-]{1,64}$`` for the name as the client sees it, and the longest
client-side form ``mcp__self__<exposed>`` (Claude Code) must also fit in 64 chars.
Shape is ``<ns>__<tool>``; a builtin whose tool name already starts with ``<ns>_``
(``notes_search``) keeps its own name. When too long: abbreviate the namespace, then
the words of the tool name, and only as a last resort append a hash suffix.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection

CLIENT_PREFIX = "mcp__self__"
MAX_NAME = 64
MAX_EXPOSED = MAX_NAME - len(CLIENT_PREFIX)  # 53
MAX_NS = 12
NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_BAD = re.compile(r"[^a-zA-Z0-9_-]+")
_NS_BAD = re.compile(r"[^a-z0-9]+")
_HASH_LEN = 6


def is_valid(exposed: str) -> bool:
    return bool(NAME_RE.match(exposed)) and len(CLIENT_PREFIX + exposed) <= MAX_NAME


def slug_namespace(ns: str) -> str:
    """Namespace slug: lowercase ``[a-z0-9]``, at most 12 chars (ARCH §4.7)."""
    s = _NS_BAD.sub("", ns.lower())[:MAX_NS]
    return s or "svc"


def sanitize_tool(name: str) -> str:
    s = _BAD.sub("_", name).strip("_")
    s = re.sub(r"_{3,}", "__", s)
    return s or "tool"


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:_HASH_LEN]


def _abbrev_words(tool: str, budget: int) -> str:
    """Shorten the longest words first (keep 4 chars each) until ``tool`` fits ``budget``."""
    words = [w for w in re.split(r"([_-])", tool)]
    while len("".join(words)) > budget:
        idx = max((i for i, w in enumerate(words) if w not in "_-"),
                  key=lambda i: (len(words[i]), -i), default=None)
        if idx is None or len(words[idx]) <= 4:
            break
        words[idx] = words[idx][:max(4, len(words[idx]) - (len("".join(words)) - budget))]
    return "".join(words)


def exposed_name(namespace: str, tool: str, *, taken: Collection[str] = ()) -> str:
    """Deterministic, valid and unique (against ``taken``) exposed name."""
    ns = slug_namespace(namespace)
    t = sanitize_tool(tool)
    if t == ns or (t.startswith(ns + "_") and not t.startswith(ns + "__")):
        base = t  # builtin already namespaced: notes_search
        ns_part, tool_part, sep = "", t, ""
    else:
        ns_part, tool_part, sep = ns, t, "__"
        base = f"{ns_part}{sep}{tool_part}"
    if len(base) > MAX_EXPOSED and ns_part:
        ns_part = ns_part[:6]
        base = f"{ns_part}{sep}{tool_part}"
    if len(base) > MAX_EXPOSED:
        tool_part = _abbrev_words(tool_part, MAX_EXPOSED - len(ns_part) - len(sep))
        base = f"{ns_part}{sep}{tool_part}"
    if len(base) > MAX_EXPOSED or base in taken:
        h = _short_hash(f"{namespace}/{tool}")
        keep = MAX_EXPOSED - len(ns_part) - len(sep) - _HASH_LEN - 1
        base = f"{ns_part}{sep}{tool_part[:keep].rstrip('_-')}_{h}"
        n = 0
        while base in taken:  # pathological: same hash prefix
            n += 1
            h = _short_hash(f"{namespace}/{tool}/{n}")
            base = f"{ns_part}{sep}{tool_part[:keep].rstrip('_-')}_{h}"
    assert is_valid(base), base
    return base
