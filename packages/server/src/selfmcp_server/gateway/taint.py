"""Session taint (WS-Gateway, M3; ARCH §4.10, ADR 0020 #15/#16, ADR 0041).

A connection that has just read sensitive data must not be able to carry it out. After such
a read the ``client_connection`` is tainted for 10 minutes; while tainted, calls that could
move data out become drafts the owner sees first. Rules are pure functions here; the
dispatcher asks ``source`` after a call and ``must_draft`` before one.

What taints (``source``): a tool marked ``sensitive_output`` (manifest hint, raise-only),
the vault reveal tools, ``events_recent``, and a builtin result flagged ``sensitive`` (notes
under a folder marked sensitive).
What is held while tainted (``must_draft``): scaffold writes; posts to a space thread that
guests read; ``write`` on any non-builtin
upstream; and every call, reads included, to a networked instance of trust
``community``/``user``/``ai`` (read labels are not enforced for code with network access).
``send`` is a draft with or without taint.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import CatalogEntry, ToolResult
from selfmcp_core.contracts.inbox import TaintReason
from selfmcp_core.db.models import ClientConnection

log = logging.getLogger(__name__)

TAINT_TTL = timedelta(minutes=10)
UNTRUSTED: frozenset[str] = frozenset({"community", "user", "ai"})
SENSITIVE_TOOLS: frozenset[str] = frozenset({"vault_reveal", "vault_totp", "events_recent"})
SCAFFOLD_TOOLS: frozenset[str] = frozenset({"connectors_scaffold", "connectors_write_file"})
# Builtins whose output guests read (ADR 0091): for a tainted owner connection they are a
# way out of the server like a send. Owner notes writes into shared folders are held by
# ``modules.spaces.NotesGuard`` (it knows the space items).
GUEST_VISIBLE_TOOLS: frozenset[str] = frozenset({"spaces_thread_post"})


def tool_names(entry: CatalogEntry) -> frozenset[str]:
    """Names a builtin may be known by: ``vault_reveal``, ``vault__reveal`` (exposed)."""
    return frozenset({entry.exposed_name, entry.name, f"{entry.namespace}_{entry.name}"})


def _kind(provider: Any) -> str | None:
    return getattr(provider, "kind", None)


def is_builtin(provider: Any) -> bool:
    return _kind(provider) == "builtin"


def networked_untrusted(provider: Any) -> bool:
    """A networked instance whose code core does not vouch for. Unknown is treated as yes:
    a provider that does not state its trust or egress gets no benefit of the doubt."""
    if provider is None or is_builtin(provider):
        return False
    trust = getattr(provider, "trust", None)
    if trust is None:
        return True  # M1 remote upstreams: someone else's server on the network
    if trust not in UNTRUSTED:
        return False
    return getattr(provider, "egress", None) != "none"


def _flagged(structured: Any) -> bool:
    if not isinstance(structured, dict):
        return False
    if structured.get("sensitive") is True:
        return True
    return any(isinstance(item, dict) and item.get("sensitive") is True
               for value in structured.values() if isinstance(value, list)
               for item in value)


def source(entry: CatalogEntry, provider: Any,
           result: ToolResult | None) -> TaintReason | None:
    """Why this call taints the session, or None. ``result`` is None for a call that went
    to the background: a sensitive tool taints as soon as it was allowed to run."""
    if entry.sensitive_output or (is_builtin(provider) and tool_names(entry) & SENSITIVE_TOOLS):
        return "sensitive_output"
    if result is not None and is_builtin(provider) and _flagged(result.structured):
        return "sensitive_output"
    return None


def must_draft(entry: CatalogEntry, provider: Any) -> bool:
    """Is this call held for the owner while its connection is tainted?"""
    if entry.effect == "send":
        return True
    if is_builtin(provider):
        return bool(tool_names(entry) & (SCAFFOLD_TOOLS | GUEST_VISIBLE_TOOLS))
    if entry.effect == "write":
        return True
    return networked_untrusted(provider)


class MemoryTaintTracker:
    """``TaintTracker`` in memory. Marks only ever extend: a later, shorter mark does not
    shorten an earlier one."""

    def __init__(self, *, clock: Clock = system_clock, ttl: timedelta = TAINT_TTL) -> None:
        self.clock = clock
        self.ttl = ttl
        self.marks: dict[UUID, tuple[TaintReason, datetime]] = {}

    async def mark(self, connection_id: UUID, reason: TaintReason, *,
                   until: datetime | None = None) -> datetime:
        end = until or self.clock.now() + self.ttl
        old = self.marks.get(connection_id)
        if old is not None and old[1] > end:
            end = old[1]
        self.marks[connection_id] = (reason, end)
        return end

    async def tainted(self, connection_id: UUID) -> TaintReason | None:
        mark = self.marks.get(connection_id)
        if mark is None:
            return None
        if mark[1] <= self.clock.now():
            del self.marks[connection_id]
            return None
        return mark[0]

    async def clear(self, connection_id: UUID) -> None:
        self.marks.pop(connection_id, None)


class PgTaintTracker(MemoryTaintTracker):
    """Memory first, ``client_connection.tainted_until`` behind it.

    The app runs one web worker (ARCH §5.7), so the process that marks is the process that
    asks; the row makes the mark survive a restart and shows it in the panel. A connection
    is read from the table once per process. A connection without a row (legacy token) is
    still tracked in memory; a database error never clears a taint.
    """

    def __init__(self, engine: Callable[[], AsyncEngine], *, clock: Clock = system_clock,
                 ttl: timedelta = TAINT_TTL) -> None:
        super().__init__(clock=clock, ttl=ttl)
        self._engine = engine
        self._loaded: set[UUID] = set()

    async def mark(self, connection_id: UUID, reason: TaintReason, *,
                   until: datetime | None = None) -> datetime:
        end = await super().mark(connection_id, reason, until=until)
        try:
            async with self._engine().begin() as conn:
                await conn.execute(
                    update(ClientConnection).where(ClientConnection.id == connection_id)
                    .values(taint_reason=reason, tainted_until=func.greatest(
                        func.coalesce(ClientConnection.tainted_until, end), end)))
        except Exception:
            log.warning("taint not persisted", exc_info=True,
                        extra={"fields": {"connection_id": str(connection_id)}})
        return end

    async def tainted(self, connection_id: UUID) -> TaintReason | None:
        if connection_id not in self._loaded:
            async with self._engine().connect() as conn:
                row = (await conn.execute(
                    select(ClientConnection.tainted_until, ClientConnection.taint_reason)
                    .where(ClientConnection.id == connection_id))).first()
            self._loaded.add(connection_id)
            if row is not None and row[0] is not None and row[0] > self.clock.now():
                reason: Any = row[1] or "sensitive_output"
                await super().mark(connection_id, reason, until=row[0])
        return await super().tainted(connection_id)

    async def clear(self, connection_id: UUID) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(
                update(ClientConnection).where(ClientConnection.id == connection_id)
                .values(tainted_until=None, taint_reason=None))
        await super().clear(connection_id)
