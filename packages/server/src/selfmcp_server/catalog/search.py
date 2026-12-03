"""Lexical + tag search over the active catalog (ARCH §3.8 "lexical first").

An in-process inverted index, rebuilt when the catalog version changes. Fields: tool name,
namespace, tags (concepts), description, parameter names/descriptions and enum values.
Query and documents are Snowball-stemmed (RU/EN); every query word is expanded with the
concepts of ``catalog/synonyms.yaml`` so "видео" meets "veo" and "clip". Words that match
nothing fall back to character-trigram similarity on tool names (typos). See ADR 0013 for
why this runs in-process rather than as a Postgres FTS query.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from selfmcp_core.contracts import CatalogEntry
from selfmcp_server.catalog.synonyms import Thesaurus
from selfmcp_server.catalog.tags import STOPWORDS, schema_texts, stem, stems, words

SCHEMA_INLINE_MAX = 400
CONCEPT = "#"


@dataclass(frozen=True)
class Weights:
    name: float = 3.0
    namespace: float = 1.5
    tags: float = 2.5
    description: float = 1.0
    param: float = 0.8
    enum: float = 1.5
    concept_factor: float = 0.9  # concept keys rank just below the literal word
    fuzzy: float = 0.6
    fuzzy_min: float = 0.45
    coverage: float = 1.0  # bonus for the share of query words matched
    usage: float = 0.10  # x log1p(calls in 30 days)


@dataclass
class _Doc:
    entry: CatalogEntry
    keys: dict[str, float] = field(default_factory=dict)
    name_words: list[str] = field(default_factory=list)

    def add(self, key: str, weight: float) -> None:
        if weight > self.keys.get(key, 0.0):
            self.keys[key] = weight


def trigrams(word: str) -> set[str]:
    w = f"  {word} "
    return {w[i:i + 3] for i in range(len(w) - 2)}


def trigram_sim(a: str, b: str) -> float:
    ta, tb = trigrams(a), trigrams(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


class SearchIndex:
    def __init__(self, entries: Sequence[CatalogEntry], thesaurus: Thesaurus,
                 weights: Weights | None = None) -> None:
        self.thesaurus = thesaurus
        self.w = weights or Weights()
        self.docs = [self._doc(e) for e in entries if e.status == "active"]
        df: dict[str, int] = {}
        for d in self.docs:
            for k in d.keys:
                df[k] = df.get(k, 0) + 1
        n = max(len(self.docs), 1)
        self.idf = {k: math.log(1.0 + n / c) for k, c in df.items()}
        self._max_idf = math.log(1.0 + n)

    def _doc(self, e: CatalogEntry) -> _Doc:
        d = _Doc(e)
        w, th = self.w, self.thesaurus

        def feed(text: str, weight: float) -> None:
            st = stems(text)
            for s in st:
                d.add(s, weight)
            for cid in th.concepts_in(st):
                d.add(CONCEPT + cid, weight * w.concept_factor)

        for text in {e.name, e.exposed_name}:
            feed(text, w.name)
            d.name_words.extend(x for x in words(text) if x not in d.name_words)
        feed(e.namespace, w.namespace)
        for cid in th.ids(e.tags_en):
            d.add(CONCEPT + cid, w.tags)
        feed(e.description, w.description)
        for kind, text in schema_texts(e.input_schema):
            feed(text, w.enum if kind == "enum" else w.param)
        return d

    def _query_keys(self, query: str) -> list[tuple[str, set[str]]]:
        toks = [t for t in words(query) if t not in STOPWORDS] or words(query)
        st = [stem(t) for t in toks]
        out = [(t, {s} | {CONCEPT + c for c in self.thesaurus.concepts_for_stem(s)})
               for t, s in zip(toks, st, strict=True)]
        for i in range(len(st) - 1):  # two-word synonyms ("pull request", "умный дом")
            for c in self.thesaurus.bigram.get((st[i], st[i + 1]), ()):
                out[i][1].add(CONCEPT + c)
                out[i + 1][1].add(CONCEPT + c)
        return out

    def search(self, query: str, *, namespaces: set[str] | None = None, limit: int = 8,
               usage: dict[str, float] | None = None,
               allow: Callable[[CatalogEntry], bool] | None = None,
               ) -> list[tuple[CatalogEntry, float]]:
        q = self._query_keys(query)
        if not q:
            return []
        usage = usage or {}
        scored: list[tuple[CatalogEntry, float]] = []
        for d in self.docs:
            if namespaces is not None and d.entry.namespace not in namespaces:
                continue
            if allow is not None and not allow(d.entry):
                continue
            total = 0.0
            matched = 0
            for tok, keys in q:
                best = max((d.keys.get(k, 0.0) * self.idf.get(k, 0.0) for k in keys),
                           default=0.0)
                if best <= 0.0 and len(tok) >= 4:
                    sim = max((trigram_sim(tok, nw) for nw in d.name_words if len(nw) >= 3),
                              default=0.0)
                    if sim >= self.w.fuzzy_min:
                        best = self.w.fuzzy * self.w.name * sim * self._max_idf * 0.5
                if best > 0.0:
                    matched += 1
                    total += best
            if matched == 0:
                continue
            norm = self.w.name * self._max_idf
            score = total / (len(q) * norm) + self.w.coverage * matched / len(q)
            score += self.w.usage * math.log1p(usage.get(d.entry.exposed_name, 0.0))
            scored.append((d.entry, round(score, 6)))
        scored.sort(key=lambda t: (-t[1], t[0].exposed_name))
        return scored[:limit]


# ------------------------------------------------------------------ schema_inline

def _type_of(s: dict[str, Any]) -> str:
    t = s.get("type")
    if isinstance(t, list):
        t = "|".join(str(x) for x in t if x != "null") or "any"
    if t == "integer":
        t = "int"
    if t == "boolean":
        t = "bool"
    if t is None:
        if "enum" in s:
            t = "enum"
        elif any(k in s for k in ("anyOf", "oneOf")):
            t = "any"
        else:
            t = "any"
    return str(t)


def _one(name: str, s: dict[str, Any], required: bool) -> str:
    part = f"{name}:{_type_of(s)}"
    if isinstance(s.get("enum"), list):
        vals = [json.dumps(v, ensure_ascii=False).replace('"', "'") for v in s["enum"][:6]]
        part += " " + "|".join(vals) + ("|…" if len(s["enum"]) > 6 else "")
    lo, hi = s.get("minimum"), s.get("maximum")
    if lo is not None or hi is not None:
        part += f" {'' if lo is None else lo}-{'' if hi is None else hi}"
    if s.get("type") == "object" and isinstance(s.get("properties"), dict):
        part += "{" + ",".join(list(s["properties"])[:6]) + "}"
    if s.get("type") == "array" and isinstance(s.get("items"), dict):
        part += f"[{_type_of(s['items'])}]"
    if required:
        part += " (required)"
    return part


def schema_inline(schema: dict[str, Any], max_chars: int = SCHEMA_INLINE_MAX) -> str:
    """Compact call signature: ``prompt:string (required); duration_s:int 1-8``."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return "no arguments"
    req = set(schema.get("required") or [])
    names = sorted(props, key=lambda n: (n not in req, list(props).index(n)))
    parts = [_one(n, props[n] if isinstance(props[n], dict) else {}, n in req) for n in names]
    text = "; ".join(parts)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rsplit(";", 1)[0] + "; …"
    return text
