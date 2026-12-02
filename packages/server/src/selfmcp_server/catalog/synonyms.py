"""Synonym groups (``catalog/synonyms.yaml``, also package data): the tag vocabulary (ARCH §3.8).

A concept is a group of RU/EN words. Matching is on Snowball stems; two-word entries match
as a phrase. Labels (first word per language) are the only words tags may carry.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

SYNONYMS_ENV = "SELFMCP_CATALOG_SYNONYMS_PATH"
# Canonical source: repo ``catalog/synonyms.yaml``; this package ships a byte-identical copy
# (``selfmcp_server/catalog/synonyms.yaml``, guarded by a test) so wheels and the app image
# carry it without extra COPY steps.
PACKAGED_NAME = "synonyms.yaml"

# Verbs and generic words; capability lines prefer domain nouns and show one of these at most.
ACTION_CONCEPTS = frozenset({
    "text", "data", "user", "time",
    "search", "read", "list", "update", "delete", "create_item", "move", "share", "schedule",
    "convert", "run", "cancel", "approve", "status", "history", "connect", "generate", "send",
    "upload", "download", "edit_media", "echo", "summary", "classify", "math", "random",
})


@dataclass(frozen=True)
class Concept:
    id: str
    en: tuple[str, ...]
    ru: tuple[str, ...]


@dataclass
class Thesaurus:
    concepts: dict[str, Concept] = field(default_factory=dict)
    unigram: dict[str, frozenset[str]] = field(default_factory=dict)
    bigram: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    by_label: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Thesaurus:
        from selfmcp_server.catalog.tags import stems

        th = cls()
        uni: dict[str, set[str]] = {}
        bi: dict[tuple[str, str], set[str]] = {}
        for cid, group in (data.get("concepts") or {}).items():
            en = tuple(str(w).lower() for w in group.get("en") or ())
            ru = tuple(str(w).lower().replace("ё", "е") for w in group.get("ru") or ())
            if not en or not ru:
                raise ValueError(f"concept {cid!r} needs at least one en and one ru word")
            c = Concept(str(cid), en, ru)
            th.concepts[c.id] = c
            th.by_label[en[0]] = c.id
            th.by_label[ru[0]] = c.id
            for term in (*en, *ru):
                st = stems(term, keep_stopwords=True)
                if len(st) == 1:
                    uni.setdefault(st[0], set()).add(c.id)
                elif len(st) >= 2:
                    bi.setdefault((st[0], st[1]), set()).add(c.id)
        th.unigram = {k: frozenset(v) for k, v in uni.items()}
        th.bigram = {k: frozenset(v) for k, v in bi.items()}
        return th

    @classmethod
    def load(cls, path: Path) -> Thesaurus:
        with path.open(encoding="utf-8") as fh:
            return cls.from_mapping(yaml.safe_load(fh) or {})

    def concepts_in(self, stem_seq: Sequence[str]) -> set[str]:
        out: set[str] = set()
        for i, s in enumerate(stem_seq):
            out |= self.unigram.get(s, frozenset())
            if i + 1 < len(stem_seq):
                out |= self.bigram.get((s, stem_seq[i + 1]), frozenset())
        return out

    def concepts_for_stem(self, s: str) -> frozenset[str]:
        return self.unigram.get(s, frozenset())

    def label_en(self, cid: str) -> str:
        return self.concepts[cid].en[0]

    def label_ru(self, cid: str) -> str:
        return self.concepts[cid].ru[0]

    def concept_of_label(self, label: str) -> str | None:
        return self.by_label.get(label.lower())

    def labels(self) -> set[str]:
        return set(self.by_label)

    def pair_count(self) -> int:
        """Synonym pairs: every non-label word linked to its concept label."""
        return sum(len(c.en) + len(c.ru) - 2 + 1 for c in self.concepts.values())

    def ids(self, labels: Iterable[str]) -> list[str]:
        return [cid for lab in labels if (cid := self.concept_of_label(lab)) is not None]


class ThesaurusMissing(RuntimeError):
    """No synonyms file: tags, capability lines and RU/EN search expansion would be off."""


def find_synonyms_path() -> Path | None:
    """``SELFMCP_CATALOG_SYNONYMS_PATH`` -> packaged copy (wheel / app image) -> repo file."""
    env = os.environ.get(SYNONYMS_ENV)
    if env:
        return Path(env)
    packaged = resources.files("selfmcp_server.catalog").joinpath(PACKAGED_NAME)
    if packaged.is_file():
        return Path(str(packaged))
    for parent in Path(__file__).resolve().parents:
        cand = parent / "catalog" / "synonyms.yaml"
        if cand.is_file():
            return cand
    return None


@lru_cache(maxsize=4)
def load_thesaurus(path: str | None = None, *, required: bool = False) -> Thesaurus:
    p = Path(path) if path else find_synonyms_path()
    if p is None or not p.is_file():
        if required:
            raise ThesaurusMissing(f"catalog synonyms file not found ({p or 'no path'}); set "
                                   f"{SYNONYMS_ENV} or reinstall selfmcp-server")
        log.warning("catalog synonyms file not found; tags and RU/EN expansion are off")
        return Thesaurus()
    th = Thesaurus.load(p)
    if required and not th.concepts:
        raise ThesaurusMissing(f"catalog synonyms file {p} has no concepts")
    return th
