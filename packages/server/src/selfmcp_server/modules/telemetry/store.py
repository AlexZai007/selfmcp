"""``stats_report`` rows: one per UTC day, the exact bytes sent (ADR 0074 #6)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_server.modules.telemetry.reporter import ReportStatus, StoredReport

# pg_advisory_lock key of the daily send: one sender at a time across every process
# (``selfmcp serve --workers N``) and the worker; released with the session if it dies
LOCK_KEY = 0x5E1F_57A7  # "selfstat"


def _row(r: tuple[Any, ...]) -> StoredReport:
    day, payload, status, attempts = r
    return StoredReport(day, str(payload).encode("utf-8"), status, int(attempts))


class PgReportStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @contextlib.asynccontextmanager
    async def exclusive(self) -> AsyncIterator[bool]:
        async with self.engine.connect() as conn:
            got = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                           {"k": LOCK_KEY})).scalar())
            await conn.commit()
            try:
                yield got
            finally:
                if got:
                    await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
                    await conn.commit()

    async def get(self, day: date) -> StoredReport | None:
        async with self.engine.connect() as conn:
            r = (await conn.execute(text(
                "SELECT day, payload_json, status, attempts FROM stats_report WHERE day = :d"),
                {"d": day})).first()
        return _row(tuple(r)) if r else None

    async def put(self, day: date, payload: bytes) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO stats_report (day, payload_json) VALUES (:d, :p) "
                "ON CONFLICT (day) DO NOTHING"), {"d": day, "p": payload.decode("utf-8")})

    async def mark(self, day: date, status: ReportStatus, *, sent_at: datetime | None) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "UPDATE stats_report SET status = :s, attempts = attempts + 1, "
                "sent_at = coalesce(:t, sent_at) WHERE day = :d"),
                {"s": status, "t": sent_at, "d": day})

    async def last(self) -> StoredReport | None:
        async with self.engine.connect() as conn:
            r = (await conn.execute(text(
                "SELECT day, payload_json, status, attempts FROM stats_report "
                "ORDER BY day DESC LIMIT 1"))).first()
        return _row(tuple(r)) if r else None
