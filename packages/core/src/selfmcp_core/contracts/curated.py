"""Curated catalog entries, the official-registry snapshot, tags, effects review and
``catalog_annotate`` (PLAN M4; ARCH §3.8, §4.3, §4.4a, §4.14; ADR 0050).

Pure types and pure validators: no I/O. The loader of ``catalog/connectors/`` and the
snapshot importer live in ``selfmcp_server.catalog`` (WS-Catalog).

A curated entry is three files in ``catalog/connectors/``: ``<id>.yaml`` (the manifest;
trust ``curated`` comes from this path + the release digests, never from the file),
``<id>.lock`` (npm/PyPI lockfile, absent for ``remote`` and ``oci`` sources) and
``<id>.catalog.yaml`` (the review record: expected tools, effects, pre-generated tags).
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.types import Effect, SourceKind

# ------------------------------------------------------------------ ids and tags

CATALOG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
CURATED_MIN = 10  # PLAN M4: at least ten curated entries

# Tags are words only (ARCH §3.8, U6): lowercase, 1-3 words, no punctuation besides "-".
TAG_EN_RE = re.compile(r"^[a-z0-9]+(?:[ -][a-z0-9]+){0,2}$")
TAG_RU_RE = re.compile(r"^[а-яё0-9]+(?:[ -][а-яё0-9]+){0,2}$")
TAG_MAX_LEN = 40
TAGS_MIN, TAGS_MAX = 4, 8  # per language, per tool (ARCH §3.8)
SUMMARY_WORDS_MAX = 12  # ``catalog_annotate`` summary: words, not prose
SUMMARY_WORD_RE = re.compile(r"^[a-zа-яё0-9-]{1,24}$")

# Where a tool's tags came from, in ARCH §3.8 order. ``offline`` = tokenizer fallback.
TagSource = Literal["curated", "llm", "agent", "annotate", "offline"]
# Unreviewed tags count half in ranking (ADR 0020 #3); curated ones are reviewed by us.
REVIEWED_TAG_SOURCES: frozenset[str] = frozenset({"curated"})


class TagError(ValueError):
    pass


def validate_tags(tags: Sequence[str], lang: Literal["en", "ru"], *,
                  min_count: int = TAGS_MIN, max_count: int = TAGS_MAX) -> tuple[str, ...]:
    """Normalise (strip, lowercase, dedupe in order) and check one tag list.

    Raises ``TagError`` naming the first bad tag; the text never reaches a model unchecked.
    """
    pattern = TAG_EN_RE if lang == "en" else TAG_RU_RE
    out: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            raise TagError(f"{lang} tag is not a string")
        t = " ".join(raw.strip().lower().split())
        if len(t) > TAG_MAX_LEN or not pattern.fullmatch(t):
            raise TagError(f"{lang} tag {t[:TAG_MAX_LEN]!r} is not words only")
        if t not in out:
            out.append(t)
    if not min_count <= len(out) <= max_count:
        raise TagError(f"{lang}: {len(out)} tags, need {min_count}-{max_count}")
    return tuple(out)


def validate_summary_words(words: Sequence[str]) -> tuple[str, ...]:
    out = tuple(w.strip().lower() for w in words)
    if not 1 <= len(out) <= SUMMARY_WORDS_MAX:
        raise TagError(f"summary: {len(out)} words, need 1-{SUMMARY_WORDS_MAX}")
    for w in out:
        if not SUMMARY_WORD_RE.fullmatch(w):
            raise TagError(f"summary word {w[:24]!r} is not a word")
    return out


# ------------------------------------------------------------------ curated entries

@dataclass(frozen=True)
class CuratedTool:
    """What the review record says about one tool. ``effect`` is authoritative for a
    curated instance; ``tags_*`` are pre-generated and reviewed (ARCH §3.8 source 1)."""

    name: str  # upstream-native tool name
    effect: Effect
    tags_en: tuple[str, ...]
    tags_ru: tuple[str, ...]
    sensitive_output: bool = False


@dataclass(frozen=True)
class CuratedEntry:
    id: str  # catalog id == manifest id == file stem
    title: str
    source_kind: SourceKind
    manifest_path: str  # relative to the catalog root, ``connectors/<id>.yaml``
    manifest_hash: str  # ``selfmcp_core.connectors.manifest_hash`` of the parsed manifest
    artifact_pin: str  # lockfile sha256 | image digest | remote URL hash; == release digests
    tools: tuple[CuratedTool, ...]
    summary_words: tuple[str, ...]  # capability-map words for this service
    lock_path: str | None = None  # ``connectors/<id>.lock`` for npm/pypi
    reviewed_at: str = ""  # ISO date of the last human review
    server_json_lossless: bool = False  # export -> import round trip checked (PLAN M4)
    upstream_registry_name: str | None = None  # official registry name, if any

    def tool(self, name: str) -> CuratedTool | None:
        return next((t for t in self.tools if t.name == name), None)


def validate_curated_entry(entry: CuratedEntry) -> list[str]:
    """Problems with one entry (empty = fine). Pure; the loader adds file checks."""
    errs: list[str] = []
    if not CATALOG_ID_RE.fullmatch(entry.id):
        errs.append(f"id {entry.id!r} is not a catalog id")
    if entry.manifest_path != f"connectors/{entry.id}.yaml":
        errs.append("manifest_path must be connectors/<id>.yaml")
    if entry.source_kind in ("npm", "pypi") and entry.lock_path != f"connectors/{entry.id}.lock":
        errs.append("npm/pypi entries ship connectors/<id>.lock")
    if entry.source_kind in ("git", "local"):
        errs.append(f"{entry.source_kind} sources are not curated in alpha")
    if not entry.tools:
        errs.append("no tools listed")
    if not entry.artifact_pin:
        errs.append("artifact_pin is empty")
    names = [t.name for t in entry.tools]
    if len(set(names)) != len(names):
        errs.append("duplicate tool names")
    for t in entry.tools:
        for lang, tags in (("en", t.tags_en), ("ru", t.tags_ru)):
            try:
                validate_tags(tags, lang)  # type: ignore[arg-type]
            except TagError as e:
                errs.append(f"{t.name}: {e}")
    try:
        validate_summary_words(entry.summary_words)
    except TagError as e:
        errs.append(str(e))
    return errs


class CuratedCatalog(Protocol):
    """The shipped catalog (WS-Catalog). Read-only at runtime; ``connect(service)`` deep-links
    only to ids listed here (S30)."""

    def ids(self) -> Sequence[str]: ...
    def get(self, catalog_id: str) -> CuratedEntry | None: ...
    def manifest_text(self, catalog_id: str) -> str: ...
    def release_digests(self) -> tuple[Mapping[str, str], Mapping[str, str]]:
        """(catalog id -> artifact pin, catalog id -> manifest hash), the two tables of
        ``selfmcp_core.connectors.trust.ReleaseDigests`` for this catalog."""
        ...


# ------------------------------------------------------------------ registry snapshot

RegistryStatus = Literal["active", "deprecated", "deleted"]
SnapshotState = Literal["running", "complete", "failed"]
REGISTRY_META_KEY = "io.modelcontextprotocol.registry/official"
SNAPSHOT_MAX_ENTRIES = 50_000  # a page loop that never ends is a bug or an attack
SNAPSHOT_MAX_DOC_BYTES = 64 * 1024  # one ``server.json`` larger than this is skipped


@dataclass(frozen=True)
class RegistryEntry:
    """One ``server.json`` from the official registry, stored as data. Always trust
    ``community`` and "unreviewed" (ARCH §4.14 #1); text in it is untrusted content."""

    registry_name: str  # ``io.github.x/y``
    version: str
    server_json: Mapping[str, Any] = field(repr=False)
    status: RegistryStatus = "active"
    is_latest: bool = True
    published_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class RegistryPage:
    entries: Sequence[RegistryEntry]
    next_cursor: str | None = None


@dataclass(frozen=True)
class RegistrySnapshot:
    id: str  # "rs_..."
    started_at: datetime
    state: SnapshotState
    finished_at: datetime | None = None
    entry_count: int = 0
    skipped: int = 0  # oversized / unparsable docs
    sha256: str = ""  # over the sorted (name, version, doc hash) list: unchanged = same
    error: str | None = None  # scrubbed, code-like


class RegistrySource(Protocol):
    """Pages of the official registry (``GET /v0/servers?cursor=&limit=``). The real one
    goes through the egress helper; the snapshot job runs in the worker, never from a
    model-channel call (ADR 0020 #12)."""

    async def page(self, cursor: str | None, limit: int) -> RegistryPage: ...


class RegistrySnapshots(Protocol):
    """Stored snapshots. Only one is ``current``: the newest ``complete`` one."""

    async def begin(self) -> RegistrySnapshot: ...
    async def add(self, snapshot_id: str, entries: Sequence[RegistryEntry]) -> int: ...
    async def finish(self, snapshot_id: str, *, state: SnapshotState,
                     error: str | None = None) -> RegistrySnapshot: ...
    async def current(self) -> RegistrySnapshot | None: ...
    async def docs(self) -> Sequence[Mapping[str, Any]]:
        """``server.json`` docs of the current snapshot, latest active version per name:
        what ``InferCatalog.snapshot`` takes (offline inference)."""
        ...
    async def lookup(self, registry_name: str) -> RegistryEntry | None: ...


# ------------------------------------------------------------------ effects review

EffectProposalSource = Literal["manifest", "registry_meta", "annotations", "owner"]
EFFECT_RANK: Mapping[str, int] = {"read": 0, "write": 1, "send": 2}


def is_lowering(current: Effect, proposed: Effect) -> bool:
    """Lowering (send -> read) needs a passkey approval; raising never does (ARCH §4.10)."""
    return EFFECT_RANK[proposed] < EFFECT_RANK[current]


@dataclass(frozen=True)
class EffectProposal:
    connector_id: str
    tool: str  # upstream-native name
    current: Effect
    proposed: Effect
    source: EffectProposalSource
    reason: str = ""  # core-written, never upstream text


@dataclass(frozen=True)
class EffectDecision:
    """One line of a bulk action: ``tools`` is a glob over native names (``*`` = all)."""

    connector_id: str
    tools: str
    effect: Effect | Literal["accept"]  # "accept" = take every pending proposal as is

    def matches(self, tool: str) -> bool:
        return fnmatch.fnmatchcase(tool, self.tools)


@dataclass(frozen=True)
class BulkReviewResult:
    changed: int
    lowered: int  # how many went down; > 0 means the approval was required
    unchanged: int
    # approval target for exactly this outcome (``effects:bulk:<hash>``, hash over the
    # sorted (connector, tool, current, new) changes) and the changes themselves, so the
    # confirm page shows what the passkey lowers; empty when the store does not compute it
    target: str = ""
    changes: tuple[tuple[str, str, str, str], ...] = ()


class EffectsReview(Protocol):
    """Panel Inbox bulk actions over effect proposals (PLAN M4). ``apply`` with any lowering
    requires an ``ApprovalToken`` for ``connector.update`` on target ``effects:bulk:<hash>``
    (hash over the planned outcome: sorted (connector, tool, current, new) changes, so a
    tool added or re-proposed after the preview voids the approval), consumed once."""

    async def pending(self, connector_id: str | None = None) -> Sequence[EffectProposal]: ...
    async def apply(self, decisions: Sequence[EffectDecision], *, actor: str,
                    approval: Any | None = None) -> BulkReviewResult: ...


# ------------------------------------------------------------------ catalog_annotate

@dataclass(frozen=True)
class Annotation:
    """``catalog_annotate(service, summary_words, tags)`` (ARCH §3.8 source 4): words only,
    validated, logged, reversible in the panel. Applies to unreviewed tags only: it never
    overrides curated tags."""

    id: str  # "an_..."
    upstream_id: str
    summary_words: tuple[str, ...]
    tags_en: tuple[str, ...]
    tags_ru: tuple[str, ...]
    principal_id: str
    created_at: datetime
    call_id: str | None = None
    reverted_at: datetime | None = None


class Annotations(Protocol):
    async def add(self, upstream_id: str, *, summary_words: Sequence[str],
                  tags_en: Sequence[str], tags_ru: Sequence[str], principal_id: str,
                  call_id: str | None = None) -> Annotation: ...
    async def revert(self, annotation_id: str, *, actor: str) -> bool: ...
    async def list(self, upstream_id: str | None = None) -> Sequence[Annotation]: ...
