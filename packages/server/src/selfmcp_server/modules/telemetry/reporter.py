"""The daily statistics report and the hourly heartbeat: decide, build, store the exact
bytes, send (ARCH §12.2, S23; ADR 0074 #6, ADR 0075, ADR 0105).

Order of checks on every tick: the send rule first (``stats_enabled``: the wizard said
yes, ``SELFMCP_TELEMETRY`` is not ``0``, an endpoint is configured), so nothing is even
gathered before the wizard choice. One payload per UTC day, stored verbatim before it is
sent; a retry sends the same bytes (same daily id), never a fresh payload. The heartbeat
(when a ``BeatStore`` is given) goes out at most once per ``BEAT_EVERY`` under the same
rule and the same lock; its last bytes are kept so the panel shows them verbatim.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.stats import (
    HEARTBEAT_PATH,
    RELAY_PATH,
    HeartbeatInputs,
    StatsInputs,
    build_heartbeat,
    build_payload,
    new_daily_id,
    new_install_id,
    stats_enabled,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
# The loop ticks hourly; a beat within the last 50 min means "not due yet", so two
# processes or a restart never send two in one hour, and drift never skips an hour.
BEAT_EVERY = timedelta(minutes=50)
ReportStatus = Literal["pending", "sent", "failed"]
TickResult = Literal["off", "busy", "already_sent", "sent", "failed", "gave_up"]
BeatResult = Literal["off", "not_due", "sent", "failed"]


@dataclass(frozen=True)
class LastBeat:
    at: datetime
    body: bytes
    status: int  # HTTP status, 0 when the network failed


class BeatStore(Protocol):
    async def install_id(self) -> str:
        """The install id, made (random) on first use."""
    async def rotate(self) -> str:
        """Replace the install id with a fresh random one; returns it."""
    async def last(self) -> LastBeat | None: ...
    async def record(self, beat: LastBeat) -> None: ...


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
    beat_collect: Callable[[], Awaitable[HeartbeatInputs]] | None = None
    beats: BeatStore | None = None

    def enabled(self) -> bool:
        return stats_enabled(self.choice(), self.env_enabled, self.endpoint)

    async def preview(self) -> bytes:
        """What today's payload would be (shown by ``selfmcp telemetry show``; not stored,
        not sent)."""
        return build_payload(await self.collect(), self.allow_list,
                             new_daily_id()).to_bytes()

    async def preview_beat(self) -> bytes | None:
        """What the next heartbeat would be (not stored, not sent)."""
        if self.beats is None or self.beat_collect is None:
            return None
        return build_heartbeat(await self.beat_collect(),
                               await self.beats.install_id()).to_bytes()

    async def tick(self) -> TickResult:
        if not self.enabled():
            return "off"
        async with self.store.exclusive() as mine:
            if not mine:
                return "busy"
            try:
                await self._beat()
            except Exception:
                log.warning("statistics: heartbeat failed", exc_info=True)
            return await self._tick()

    async def beat(self) -> BeatResult:
        """One heartbeat when due (the loop calls it through ``tick``)."""
        if not self.enabled():
            return "off"
        async with self.store.exclusive() as mine:
            if not mine:
                return "not_due"
            return await self._beat()

    async def _beat(self) -> BeatResult:
        if self.beats is None or self.beat_collect is None:
            return "off"
        assert self.endpoint
        now = self.clock.now()
        last = await self.beats.last()
        if last is not None and now - last.at < BEAT_EVERY:
            return "not_due"
        body = build_heartbeat(await self.beat_collect(),
                               await self.beats.install_id()).to_bytes()
        try:
            status = await self.send(self.endpoint.rstrip("/") + HEARTBEAT_PATH, body)
        except Exception as exc:
            log.info("statistics: heartbeat failed (%s)", type(exc).__name__)
            status = 0
        await self.beats.record(LastBeat(now, body, status))
        return "sent" if 200 <= status < 300 else "failed"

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


class MemoryBeatStore:
    def __init__(self) -> None:
        self.id: str | None = None
        self.beat: LastBeat | None = None

    async def install_id(self) -> str:
        if self.id is None:
            self.id = new_install_id()
        return self.id

    async def rotate(self) -> str:
        self.id = new_install_id()
        return self.id

    async def last(self) -> LastBeat | None:
        return self.beat

    async def record(self, beat: LastBeat) -> None:
        self.beat = beat
