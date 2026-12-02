"""Capability map: one template line per connected service (ARCH §3.4).

``gemini - image, video, speech / картинка, видео, озвучка (23 tools)``

Built only from namespaces, counts and concept labels of ``catalog/synonyms.yaml``; no
upstream text and no per-tool names ever appear. Every line is validated against the
template alphabet ``[a-z0-9 ,/()-]`` + Cyrillic, and the whole map fits in 1,000 chars.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from selfmcp_core.contracts import CatalogEntry
from selfmcp_server.catalog.synonyms import ACTION_CONCEPTS, Thesaurus

MAX_MAP = 1000
MAX_LINE = 160
DOMAIN_LABELS = 3
ACTION_LABELS = 1
LINE_RE = re.compile(r"^[a-z0-9 ,/()\-а-я]+$")
_NS_KEEP = re.compile(r"[^a-z0-9-]+")


def display_ns(ns: str) -> str:
    return _NS_KEEP.sub("", ns.lower().replace("_", "-"))[:12] or "service"


def _safe(label: str) -> bool:
    return bool(LINE_RE.match(label)) and len(label) <= 30


def service_line(ns: str, entries: list[CatalogEntry], thesaurus: Thesaurus) -> str:
    count: Counter[str] = Counter()
    for e in entries:
        for cid in set(thesaurus.ids(e.tags_en)):
            count[cid] += 1
    ranked = sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))
    domain = [c for c, _ in ranked if c not in ACTION_CONCEPTS][:DOMAIN_LABELS]
    action = [c for c, _ in ranked if c in ACTION_CONCEPTS][:ACTION_LABELS]
    chosen = domain + action
    en = [lab for c in chosen if _safe(lab := thesaurus.label_en(c))]
    ru = [lab for c in chosen if _safe(lab := thesaurus.label_ru(c))]
    if any(e.effect == "send" for e in entries):
        en.append("send-with-confirm")
    n = len(entries)
    tail = f" ({n} tool{'s' if n != 1 else ''})"
    head = display_ns(ns)
    if not chosen:
        body = "no summary yet" + (", send-with-confirm" if en else "")
    else:
        body = ", ".join(en) + (" / " + ", ".join(ru) if ru else "")
    while len(head) + 3 + len(body) + len(tail) > MAX_LINE and "," in body:
        body = body.rsplit(",", 1)[0]
    line = f"{head} - {body}{tail}"
    return line if LINE_RE.match(line) else f"{head} - ({n} tools)"


def build_capability_map(entries: Iterable[CatalogEntry], thesaurus: Thesaurus) -> str:
    per_ns: dict[str, list[CatalogEntry]] = {}
    for e in entries:
        if e.status == "active":
            per_ns.setdefault(e.namespace, []).append(e)
    lines = [service_line(ns, per_ns[ns], thesaurus) for ns in sorted(per_ns)]
    # Over budget: drop the smallest services first, keep a pointer to search_tools.
    order = sorted(range(len(lines)), key=lambda i: (len(per_ns[sorted(per_ns)[i]]), -i))
    dropped: set[int] = set()

    def render() -> str:
        kept = [ln for i, ln in enumerate(lines) if i not in dropped]
        if dropped:
            kept.append(f"({len(dropped)} more services, find them via search)")
        return "\n".join(kept)

    text = render()
    for i in order:
        if len(text) <= MAX_MAP:
            break
        dropped.add(i)
        text = render()
    while len(text) > MAX_MAP and "\n" in text:  # one huge line left: keep whole lines only
        text = text.rsplit("\n", 1)[0]
    return text[:MAX_MAP]


def validate_map(text: str) -> bool:
    return len(text) <= MAX_MAP and all(LINE_RE.match(ln) for ln in text.splitlines() if ln)


def services_without_summary(entries: Iterable[CatalogEntry]) -> list[str]:
    per_ns: dict[str, bool] = {}
    for e in entries:
        if e.status == "active":
            per_ns[e.namespace] = per_ns.get(e.namespace, False) or bool(e.tags_en)
    return sorted(display_ns(ns) for ns, has in per_ns.items() if not has)
