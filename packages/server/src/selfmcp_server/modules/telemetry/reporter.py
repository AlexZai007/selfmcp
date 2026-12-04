"""The daily statistics report: decide, build, store the exact bytes, send through the
relay (ARCH §12.2, S23; ADR 0074 #6, ADR 0075).

Order of checks on every tick: the send rule first (``stats_enabled``: the wizard said
yes, ``SELFMCP_TELEMETRY`` is not ``0``, an endpoint is configured), so nothing is even
gathered before the wizard choice. One payload per UTC day, stored verbatim before it is
sent; a retry sends the same bytes (same daily id), never a fresh payload.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.stats import (
    RELAY_PATH,
    StatsInputs,
    build_payload,
    new_daily_id,
    stats_enabled,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
ReportStatus = Literal["pending", "sent", "failed"]
TickResult = Literal["off", "busy", "already_sent", "sent", "failed", "gave_up"]


@dataclass(frozen=True)
class StoredReport:
    day: date
    payload: bytes
    status: ReportStatus
    attempts: int


class ReportStore(Protocol):
    async def get(self, day: date) -> StoredReport | None: ...
    async def put(self, day: date, payload: bytes) -> None: ...
    async def mark(self, day: date, status: ReportStatus, *, sent_at: datetime | None) -> None:
        """Set the status and count one more attempt."""
    async def last(self) -> StoredReport | None: ...
    def exclusive(self) -> contextlib.AbstractAsyncContextManager[bool]:
        """Held around one tick: ``True`` when this process may send now, ``False`` when
        another one is (``selfmcp serve --workers N`` runs a loop per process)."""
        ...


class Sender(Protocol):
    async def __call__(self, url: str, body: bytes) -> int:
        """POST ``body`` (``application/json``); returns the HTTP status."""


@dataclass
class Reporter:
    collect: Callable[[], Awaitable[StatsInputs]]
    store: ReportStore
    send: Sender
    choice: Callable[[], bool | None]  # the wizard's (or later the panel's) choice
    env_enabled: bool
    endpoint: str | None
    allow_list: Sequence[str]
    clock: Clock = system_clock

    def enabled(self) -> bool:
        return stats_enabled(self.choice(), self.env_enabled, self.endpoint)

    async def preview(self) -> bytes:
        """What today's payload would be (shown by ``selfmcp telemetry show``; not stored,
        not sent)."""
        return build_payload(await self.collect(), self.allow_list,
                             new_daily_id()).to_bytes()

    async def tick(self) -> TickResult:
        if not self.enabled():
            return "off"
        async with self.store.exclusive() as mine:
            if not mine:
                return "busy"
            return await self._tick()

    async def _tick(self) -> TickResult:
        assert self.endpoint
        today = self.clock.now().date()
        rep = await self.store.get(today)
        if rep is not None and rep.status == "sent":
            return "already_sent"
        if rep is not None and rep.attempts >= MAX_ATTEMPTS:
            return "gave_up"
        if rep is None:
            payload = build_payload(await self.collect(), self.allow_list, new_daily_id())
            await self.store.put(today, payload.to_bytes())
            rep = await self.store.get(today)
            assert rep is not None
        try:
            status = await self.send(self.endpoint.rstrip("/") + RELAY_PATH, rep.payload)
        except Exception as exc:  # network: try again on a later tick
            log.info("statistics: send failed (%s)", type(exc).__name__)
            status = 0
        if 200 <= status < 300:
            await self.store.mark(today, "sent", sent_at=self.clock.now())
            return "sent"
        await self.store.mark(today, "failed", sent_at=None)
        return "failed"


class MemoryReportStore:
    def __init__(self) -> None:
        self.rows: dict[date, StoredReport] = {}
        self._lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def exclusive(self) -> AsyncIterator[bool]:
        if self._lock.locked():
            yield False
            return
        async with self._lock:
            yield True

    async def get(self, day: date) -> StoredReport | None:
        return self.rows.get(day)

    async def put(self, day: date, payload: bytes) -> None:
        self.rows.setdefault(day, StoredReport(day, payload, "pending", 0))

    async def mark(self, day: date, status: ReportStatus, *, sent_at: datetime | None) -> None:
        r = self.rows[day]
        self.rows[day] = StoredReport(day, r.payload, status, r.attempts + 1)

    async def last(self) -> StoredReport | None:
        return self.rows[max(self.rows)] if self.rows else None
