"""Purpose line: one short, sanitized line per tool for ``search_tools`` results.

Only ``search_tools`` / ``get_tool`` results carry it (per-tool text is allowed there, ARCH
§3.4). It is cut from the upstream description, stripped of markup and control characters,
and never used in instructions, ``overview`` or the capability map.
"""

from __future__ import annotations

import re

MAX_PURPOSE = 160
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁦-⁩]")
_MARKUP = re.compile(r"<[^>]{0,200}>|```.*?```|`|\*\*|__|#+\s", re.S)
_WS = re.compile(r"\s+")
_SENTENCE = re.compile(r"(?<=[.!?])\s")


def clean(text: str) -> str:
    text = _CTRL.sub(" ", text)
    text = _MARKUP.sub(" ", text)
    return _WS.sub(" ", text).strip()


def purpose_line(description: str, *, fallback: str = "") -> str:
    text = clean(description)
    if not text:
        return fallback[:MAX_PURPOSE]
    first = _SENTENCE.split(text, maxsplit=1)[0]
    if len(first) > MAX_PURPOSE:
        cut = first[: MAX_PURPOSE - 1].rsplit(" ", 1)[0]
        first = (cut or first[: MAX_PURPOSE - 1]) + "…"
    return first
