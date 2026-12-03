"""Catalog store and tiering engine (PLAN M1 Interfaces)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.tools import ToolDef
from selfmcp_core.contracts.types import Effect

EntryStatus = Literal["active", "gone", "changed", "quarantined"]


@dataclass
class CatalogEntry:
    id: int
    upstream_id: str
    namespace: str
    name: str
    exposed_name: str
    description: str
    purpose_line: str
    input_schema: dict[str, Any]
    effect: Effect
    tags_en: list[str]
    tags_ru: list[str]
    status: EntryStatus
    def_hash: str
    pinned_manual: bool
    pinned_auto: bool
    long_running: bool
    secret_slots: list[str]
    sensitive_output: bool = False  # M3: needs ``msg:read``, taints the session


@dataclass
class SearchHit:
    entry: CatalogEntry
    score: float
    schema_inline: str | None
    direct: bool


@dataclass
class Resolution:
    entry: CatalogEntry | None
    how: Literal["exact", "native", "suffix", "fuzzy", "none"]
    candidates: list[CatalogEntry]


@dataclass
class CatalogDiff:
    """Result of ``sync_upstream``: exposed names per change kind."""

    upstream_id: str
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    unchanged: int = 0
    version: int = 0  # catalog version after the sync

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.changed or self.gone)


class CatalogStore(Protocol):
    async def sync_upstream(self, upstream_id: str, namespace: str,
                            tools: list[ToolDef], *, kind: str | None = None
                            ) -> CatalogDiff:
        """``kind`` = the upstream's kind; guarding (poisoning scan, definition pinning) is
        off only for ``builtin``, and ``None`` never turns it off (ADR 0052 #5)."""
        ...
    async def get(self, exposed_name: str) -> CatalogEntry | None: ...
    async def resolve(self, raw_name: str, *, principal: Principal | None = None
                      ) -> Resolution:
        """Exact names match over every active tool (so the caller can answer
        ``insufficient_scope``); with ``principal`` every repair step (native, suffix,
        fuzzy, candidates) runs over the tools that principal may see only (F1)."""
        ...
    async def search(self, query: str, *, upstream: str | None = None, limit: int = 8,
                     principal: Principal | None = None) -> list[SearchHit]: ...
    async def active(self) -> list[CatalogEntry]: ...
    async def capability_map(self) -> str: ...  # <= 1,000 chars, template-only
    async def version(self) -> int: ...


@dataclass
class ToolView:
    tools: list[dict[str, Any]]  # MCP Tool objects in deterministic order (service first)
    instructions: str
    version: int


@dataclass
class PinChange:
    pinned: list[str] = field(default_factory=list)  # exposed names newly pinned
    unpinned: list[str] = field(default_factory=list)
    published: bool = False  # False when throttled (24 h) or no change
    version: int = 0


class TieringEngine(Protocol):
    async def view(self, principal: Principal) -> ToolView: ...
    async def recompute_pins(self, now: datetime) -> PinChange: ...
