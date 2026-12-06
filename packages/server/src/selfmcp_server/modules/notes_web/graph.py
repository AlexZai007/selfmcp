"""Links between notes (ADR 0097): Obsidian ``[[wikilinks]]`` and relative Markdown links
resolved to note paths, for the graph view and for public pages.

A wikilink names a full path or, like Obsidian, just a note name: then the note with that
name is taken (the shortest path when several share it). A Markdown link is relative to
the linking note's folder. Links inside fenced code are not links.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from selfmcp_server.modules.notes_web.render import VIEW_PREFIX

_FENCE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
_WIKI = re.compile(r"(?<!!)\[\[([^\[\]\n|#]{1,300})(?:#[^\[\]\n|]{0,200})?(?:\|[^\[\]\n]*)?\]\]")
_MD = re.compile(r"(?<!!)\[[^\]\n]*\]\(<?([^)\s>]{1,600})>?(?:\s+\"[^\"]*\")?\)")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)
MAX_NODES = 1500
# the installer stores characters Windows forbids as their full-width forms
_PORTABLE = str.maketrans({c: chr(ord(c) + 0xFEE0) for c in '<>:"|?*\\'})


def _stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def _with_ext(target: str) -> str:
    return target if "." in target.rsplit("/", 1)[-1] else target + ".md"


@dataclass
class Resolver:
    """Resolves link targets against a fixed set of note paths."""

    paths: Sequence[str]
    _exact: dict[str, str] = field(init=False, default_factory=dict)
    _by_name: dict[str, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        for p in sorted(self.paths, key=lambda x: (x.count("/"), len(x), x)):
            self._exact.setdefault(p.casefold(), p)
            self._by_name.setdefault(_stem(p).casefold(), p)  # shortest path wins

    def wiki(self, target: str) -> str | None:
        t = target.strip().strip("/")
        if not t:
            return None
        for cand in dict.fromkeys((t, t.translate(_PORTABLE))):
            hit = self._exact.get(_with_ext(cand).casefold())
            if hit is None and "/" not in cand:
                hit = self._by_name.get(_stem(_with_ext(cand)).casefold())
            if hit is not None:
                return hit
        return None

    def find(self, target: str) -> str | None:
        """A note for a link target that did not match a path: a path that differs only
        in case or renamed characters, else (like Obsidian) a note with that name."""
        t = target.strip().strip("/")
        hit = self.wiki(t)
        if hit is None and "/" in t:
            hit = self.wiki(t.rsplit("/", 1)[-1])
        return hit

    def relative(self, src: str, target: str) -> str | None:
        t = unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
        if not t or _SCHEME.match(t):
            return None
        if t.startswith(VIEW_PREFIX):  # a rendered wikilink
            return self.wiki(t[len(VIEW_PREFIX):])
        if t.startswith("/"):
            return None
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(src), t))
        if joined.startswith("../") or joined == "..":
            return None
        return self._exact.get(_with_ext(joined).casefold())

    def links(self, src: str, text: str) -> set[str]:
        """Note paths ``src`` links to (never itself)."""
        body = _FENCE.sub("", text)
        out = {self.wiki(m.group(1)) for m in _WIKI.finditer(body)}
        out |= {self.relative(src, m.group(1)) for m in _MD.finditer(body)}
        out.discard(None)
        out.discard(src)
        return {p for p in out if p is not None}


def top_folder(path: str) -> str:
    return path.split("/", 1)[0] if "/" in path else ""


def build_graph(notes: Iterable[tuple[str, str]], *, keep: Any = None) -> dict[str, Any]:
    """``{"nodes": [{"id", "label", "group"}], "links": [[i, j]], "groups": [top folder
    of group i], "truncated"}``.
    ``keep(path)`` filters nodes (folder / space); edges only join kept nodes."""
    texts: dict[str, str] = {}
    truncated = False
    for path, text in notes:
        if keep is not None and not keep(path):
            continue
        if len(texts) >= MAX_NODES:
            truncated = True
            break
        texts[path] = text
    paths = sorted(texts)
    index = {p: i for i, p in enumerate(paths)}
    resolver = Resolver(paths)
    groups: dict[str, int] = {}
    nodes = []
    for p in paths:
        g = groups.setdefault(top_folder(p), len(groups))
        nodes.append({"id": p, "label": _stem(p), "group": g % 8})
    edges = sorted({(index[p], index[q]) for p in paths for q in resolver.links(p, texts[p])})
    names = [""] * min(len(groups), 8)
    for name, g in groups.items():  # groups past 8 share a colour; the first name wins
        if g < 8:
            names[g] = name
    return {"nodes": nodes, "links": [list(e) for e in edges], "groups": names,
            "truncated": truncated}
