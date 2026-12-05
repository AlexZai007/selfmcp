"""Markdown → safe HTML for the notes viewer (ARCH §8.4; ADR 0050 #10).

``markdown-it-py`` with raw HTML off, then ``nh3`` (ammonia) with a small allow-list, so a
note (possibly written by a model or pushed from a clone) can never inject markup, script,
styles or event handlers into the panel origin. Obsidian ``[[wikilinks]]`` become viewer
links; links keep only http(s), mailto and relative targets.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import nh3
from markdown_it import MarkdownIt

VIEW_PREFIX = "/notes/view/"
_WIKI = re.compile(r"(?<!!)\[\[([^\[\]\n|#]{1,300})(?:#[^\[\]\n|]{0,200})?"
                   r"(?:\|([^\[\]\n]{1,300}))?\]\]")
_FENCE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
_DEAD_LINK = re.compile(r'<a(?: (?!href=)[a-z]+="[^"]*")*>(.*?)</a>', re.S)
_FM = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
TAGS = {"p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "s", "del",
        "code", "pre", "blockquote", "ul", "ol", "li", "a", "table", "thead", "tbody", "tr",
        "th", "td", "img"}
ATTRS = {"a": {"href", "title"}, "img": {"src", "alt", "title"}, "th": {"style"},
         "td": {"style"}, "ol": {"start"}}


@lru_cache(maxsize=1)
def _md() -> MarkdownIt:
    return MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}
                      ).enable(["table", "strikethrough"])


def note_href(target: str) -> str:
    t = target.strip()
    if "." not in t.rsplit("/", 1)[-1]:
        t += ".md"
    return VIEW_PREFIX + quote(t, safe="/")


def split_front_matter(text: str) -> tuple[str, str]:
    m = _FM.match(text)
    return (m.group(0), text[m.end():]) if m else ("", text)


def _wikilinks_outside_code(text: str) -> str:
    out, last = [], 0
    for m in _FENCE.finditer(text):
        out.append(_WIKI.sub(_wiki_to_md, text[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(_WIKI.sub(_wiki_to_md, text[last:]))
    return "".join(out)


def _wiki_to_md(m: re.Match[str]) -> str:
    target, label = m.group(1).strip(), (m.group(2) or m.group(1)).strip()
    label = label.replace("[", "(").replace("]", ")")
    return f"[{label}](<{note_href(target)}>)"


def _filter_attr(tag: str, attr: str, value: str) -> str | None:
    if attr in ("href", "src"):
        v = value.strip()
        low = v.lower()
        if low.startswith(("http://", "https://", "mailto:")) or v.startswith(("/", "#")) \
                or not re.match(r"^[a-z][a-z0-9+.-]*:", low):
            return v
        return None
    if attr == "style":  # only what markdown-it emits for table alignment
        return value if re.fullmatch(r"text-align:(left|right|center)", value) else None
    return value


def render(text: str, *, rewrite: Callable[[str], str | None] | None = None) -> str:
    """Sanitized HTML of a note body (front matter is shown separately).

    ``rewrite`` (public pages, ADR 0097) gets every link target that is not http(s),
    mailto or ``#``: a wikilink arrives as ``/notes/view/<path>``, a Markdown link as
    written. It returns the new target, or None to show the link as plain text. With
    ``rewrite`` set, images are dropped (a public page loads nothing from anywhere)."""
    _, body = split_front_matter(text)
    html = _md().render(_wikilinks_outside_code(body))
    if rewrite is None:
        return nh3.clean(html, tags=TAGS, attributes=ATTRS, attribute_filter=_filter_attr,
                         url_schemes={"http", "https", "mailto"},
                         link_rel="noopener noreferrer", strip_comments=True)

    def public_filter(tag: str, attr: str, value: str) -> str | None:
        kept = _filter_attr(tag, attr, value)
        if attr != "href" or kept is None:
            return kept
        low = kept.lower()
        if low.startswith(("http://", "https://", "mailto:", "#")):
            return kept
        return rewrite(kept)

    clean = nh3.clean(html, tags=TAGS - {"img"}, attributes=ATTRS,
                      attribute_filter=public_filter, url_schemes={"http", "https", "mailto"},
                      link_rel="noopener noreferrer nofollow", strip_comments=True)
    # a link whose target was dropped is plain text (the link text is already sanitized)
    return _DEAD_LINK.sub(r'<span class="unshared">\1</span>', clean)


def links_of(text: str) -> set[str]:
    """Note paths a note links to (wikilinks and relative Markdown links), for backlinks."""
    found: set[str] = set()
    for m in _WIKI.finditer(text):
        t = m.group(1).strip()
        found.add(t if "." in t.rsplit("/", 1)[-1] else t + ".md")
    for m in re.finditer(r"\]\((?!https?:|mailto:|#)([^)\s]{1,300}\.md)\)", text):
        found.add(m.group(1).lstrip("./"))
    return found


def is_backlink(text: str, path: str) -> bool:
    """True when ``text`` links to ``path`` (full path or Obsidian's bare note name)."""
    stem = path.rsplit("/", 1)[-1]
    targets = links_of(text)
    return path in targets or stem in targets


def diff_lines(patch: str) -> list[dict[str, Any]]:
    """A unified diff as rows the template colours (never rendered as Markdown)."""
    rows = []
    for line in patch.splitlines()[:4000]:
        kind = ("add" if line.startswith("+") and not line.startswith("+++") else
                "del" if line.startswith("-") and not line.startswith("---") else
                "hunk" if line.startswith("@@") else "ctx")
        rows.append({"kind": kind, "text": line})
    return rows
