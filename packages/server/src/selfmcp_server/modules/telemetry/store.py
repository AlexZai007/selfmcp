"""``stats_report`` rows: one per UTC day, the exact bytes sent (ADR 0074 #6); the
install id and the last heartbeat in ``settings`` (ADR 0105)."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_server.modules.telemetry.reporter import LastBeat, ReportStatus, StoredReport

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


# ``settings`` rows of the heartbeat (ADR 0105); per server, never exported
INSTALL_ID_KEY = "telemetry.install_id"
LAST_BEAT_KEY = "telemetry.last_heartbeat"
_UPSERT = ("INSERT INTO settings (key, value_json) VALUES (:k, CAST(:v AS jsonb)) "
           "ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json, "
           "updated_at = now()")


class PgBeatStore:
    """The install id and the last heartbeat, in the ``settings`` table."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def _get(self, key: str) -> Any:
        async with self.engine.connect() as conn:
            return (await conn.execute(text(
                "SELECT value_json FROM settings WHERE key = :k"), {"k": key})).scalar()

    async def install_id(self) -> str:
        from selfmcp_core.contracts.stats import INSTALL_ID_RE, new_install_id

        got = await self._get(INSTALL_ID_KEY)
        if isinstance(got, str) and INSTALL_ID_RE.fullmatch(got):
            return got
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO settings (key, value_json) VALUES (:k, CAST(:v AS jsonb)) "
                "ON CONFLICT (key) DO NOTHING"),
                {"k": INSTALL_ID_KEY, "v": json.dumps(new_install_id())})
        got = await self._get(INSTALL_ID_KEY)
        if isinstance(got, str) and INSTALL_ID_RE.fullmatch(got):
            return got
        return await self.rotate()  # a broken row: replace it

    async def rotate(self) -> str:
        from selfmcp_core.contracts.stats import new_install_id

        new = new_install_id()
        async with self.engine.begin() as conn:
            await conn.execute(text(_UPSERT), {"k": INSTALL_ID_KEY, "v": json.dumps(new)})
        return new

    async def last(self) -> LastBeat | None:
        got = await self._get(LAST_BEAT_KEY)
        if not isinstance(got, dict):
            return None
        try:
            return LastBeat(datetime.fromisoformat(got["at"]), str(got["body"]).encode(),
                            int(got["status"]))
        except (KeyError, TypeError, ValueError):
            return None

    async def record(self, beat: LastBeat) -> None:
        v = {"at": beat.at.isoformat(), "body": beat.body.decode(), "status": beat.status}
        async with self.engine.begin() as conn:
            await conn.execute(text(_UPSERT), {"k": LAST_BEAT_KEY, "v": json.dumps(v)})
