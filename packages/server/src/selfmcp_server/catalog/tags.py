"""Offline tokenizer + Snowball stemming (RU/EN) + tag derivation (ARCH §3.8, source 5).

Tags are concept labels from ``catalog/synonyms.yaml`` only, never free words taken
from upstream text, so they are safe to show in model-visible summaries (U2, S5).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from functools import lru_cache
from typing import Any

import snowballstemmer

from selfmcp_server.catalog.synonyms import Thesaurus

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_TOKEN = re.compile(r"[a-zа-я0-9]+")
_CYR = re.compile(r"[а-я]")

STOPWORDS = frozenset((  # noqa: SIM905
    "a an the and or of to in on for with by from at as is are be this that it its into "
    "via your you my me i we our can will should must may any all not no use using used "
    "tool tools if then else when which what who how also only one two more most other "
    "such than these "
    "и в во на с со по для из к ко у о об от до за над под при не ни а но или же ли бы что "
    "как это этот эта эти то так мне мой моя мои его ее их все всё вы ты он она они мы "
    "через после перед без про "
).split())

TAGS_MAX = 8


@lru_cache(maxsize=2)
def _stemmer(lang: str) -> Any:
    return snowballstemmer.stemmer(lang)


@lru_cache(maxsize=65536)
def stem(word: str) -> str:
    if word.isdigit():
        return word
    lang = "russian" if _CYR.search(word) else "english"
    return str(_stemmer(lang).stemWord(word))


def words(text: str) -> list[str]:
    """Lowercased word tokens; splits camelCase, snake_case, kebab-case, dots, slashes."""
    text = _CAMEL.sub(" ", text).lower().replace("ё", "е")
    return _TOKEN.findall(text)


def stems(text: str, *, keep_stopwords: bool = False) -> list[str]:
    return [stem(w) for w in words(text) if keep_stopwords or w not in STOPWORDS]


def schema_texts(schema: Any, *, depth: int = 0) -> Iterator[tuple[str, str]]:
    """Yield ``(kind, text)`` for parameter names, descriptions and enum values of a schema."""
    if depth > 6 or not isinstance(schema, dict):
        return
    props = schema.get("properties")
    if isinstance(props, dict):
        for name, sub in props.items():
            yield "param", str(name)
            if isinstance(sub, dict):
                if isinstance(sub.get("description"), str):
                    yield "param", sub["description"]
                yield from _enum_texts(sub)
                yield from schema_texts(sub, depth=depth + 1)
    items = schema.get("items")
    if isinstance(items, dict):
        yield from _enum_texts(items)
        yield from schema_texts(items, depth=depth + 1)
    for key in ("anyOf", "oneOf", "allOf"):
        alts = schema.get(key)
        if isinstance(alts, list):
            for alt in alts:
                if isinstance(alt, dict):
                    yield from _enum_texts(alt)
                    yield from schema_texts(alt, depth=depth + 1)


def _enum_texts(schema: dict[str, Any]) -> Iterator[tuple[str, str]]:
    for key in ("enum", "examples"):
        vals = schema.get(key)
        if isinstance(vals, list):
            for v in vals[:50]:
                if isinstance(v, str | int | float):
                    yield "enum", str(v)
    const = schema.get("const")
    if isinstance(const, str):
        yield "enum", const
    default = schema.get("default")
    if isinstance(default, str) and len(default) <= 40:
        yield "enum", default


def derive_tags(thesaurus: Thesaurus, fields: Iterable[tuple[float, str]],
                limit: int = TAGS_MAX) -> tuple[list[str], list[str], list[str]]:
    """Concept ids + EN/RU labels for a tool, ranked by weighted field hits.

    ``fields`` = (weight, text) pairs, e.g. name 3.0, description 1.0, enums 1.5.
    """
    score: dict[str, float] = {}
    for weight, text in fields:
        for cid in thesaurus.concepts_in(stems(text)):
            score[cid] = score.get(cid, 0.0) + weight
    ranked = sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    ids = [cid for cid, _ in ranked]
    return ids, [thesaurus.label_en(c) for c in ids], [thesaurus.label_ru(c) for c in ids]
