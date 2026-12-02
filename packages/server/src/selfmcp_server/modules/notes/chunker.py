"""Split a Markdown note into search chunks by heading, each at most ``max_chars`` (ARCH §8.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_CHUNK_CHARS = 1200
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class Chunk:
    chunk_no: int
    heading: str
    text: str


def chunk_markdown(text: str, *, max_chars: int = MAX_CHUNK_CHARS) -> list[Chunk]:
    sections: list[tuple[str, list[str]]] = [("", [])]
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        m = None if in_fence else _HEADING.match(line)
        if m:
            sections.append((m.group(2).strip(), [line]))
        else:
            sections[-1][1].append(line)
    chunks: list[Chunk] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for piece in _split(body, max_chars):
            chunks.append(Chunk(len(chunks), heading, piece))
    return chunks


def _split(body: str, max_chars: int) -> list[str]:
    if len(body) <= max_chars:
        return [body]
    out: list[str] = []
    buf = ""
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        while len(para) > max_chars:  # one huge paragraph: cut at the last space
            cut = para.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            head, para = para[:cut].rstrip(), para[cut:].lstrip()
            if buf:
                out.append(buf)
                buf = ""
            out.append(head)
        if not para:
            continue
        if buf and len(buf) + 2 + len(para) > max_chars:
            out.append(buf)
            buf = para
        else:
            buf = f"{buf}\n\n{para}" if buf else para
    if buf:
        out.append(buf)
    return out
