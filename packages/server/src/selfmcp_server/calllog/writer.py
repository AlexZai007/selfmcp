"""Batched, non-blocking call log writer (PLAN M1 WS6, ARCH §12.1).

``record()`` only appends to an in-memory buffer (O(1), no I/O). A background task
flushes every ``flush_interval_s`` or as soon as ``batch_size`` rows are waiting. Every
string field is scrubbed at flush time, before it reaches Postgres.

Writes are idempotent (ADR 0073 #5): each row gets a ``write_key`` when it is recorded and
keeps it while it waits; the insert skips a ``(ts, write_key)`` that is already stored. A
batch that is re-queued because an error came after Postgres committed it (a lost commit
reply, a cancel on the way out) is then not written twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.contracts import CallRecord
from selfmcp_core.db.models import ToolCall
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.calllog.pgsafe import safe_text

log = logging.getLogger(__name__)

# Statuses that do not count as real use of a tool (ARCH §3.5 score excludes them).
NOT_USAGE = ("denied", "hallucinated")
_STR_FIELDS = ("call_id", "client_family", "client_mode", "protocol_version", "tool",
               "upstream", "tier", "via", "status", "error_code", "draft_id", "job_id",
               "note_commit", "eval_run_id", "principal_kind")
# The model controls ``tool`` (a hallucinated name) and indirectly ``error_code``.
MAX_FIELD = 1000
_CAPS = {"tool": 200, "error_code": 200}


def is_row_error(exc: BaseException) -> bool:
    """True when Postgres refused the row itself (SQLSTATE class 22 data exception or 23
    integrity violation), not the connection or the schema. asyncpg errors reach us as a
    generic ``DBAPIError``, so the SQLSTATE decides."""
    if isinstance(exc, DataError | IntegrityError):
        return True
    if not isinstance(exc, DBAPIError):
        return False
    orig = exc.orig
    state = getattr(orig, "sqlstate", None) or getattr(
        getattr(orig, "__cause__", None), "sqlstate", None)
    return isinstance(state, str) and state[:2] in ("22", "23")


def scrub_record(rec: CallRecord, scrubber: Scrubber,
                 write_key: uuid.UUID | None = None) -> dict[str, Any]:
    """Scrubbed, Postgres-safe row: no NUL anywhere, model-chosen fields length-capped."""
    row = asdict(rec)
    row["write_key"] = write_key
    for name in _STR_FIELDS:
        value = row.get(name)
        if isinstance(value, str):
            row[name] = safe_text(scrubber.scrub(value), _CAPS.get(name, MAX_FIELD))
    row["normalize_fixes"] = [safe_text(scrubber.scrub(str(f)), MAX_FIELD)
                              for f in rec.normalize_fixes]
    if row["ts"].tzinfo is None:
        row["ts"] = row["ts"].replace(tzinfo=UTC)
    return row


def _insert() -> Any:
    """Insert that skips rows already written (same ``ts`` and ``write_key``)."""
    return pg_insert(ToolCall).on_conflict_do_nothing(
        index_elements=[ToolCall.ts, ToolCall.write_key])


Pending = tuple[uuid.UUID, CallRecord]


class PgCallLog:
    """``CallLog`` backed by the partitioned ``tool_call`` table."""

    def __init__(self, engine: Callable[[], AsyncEngine], *, flush_interval_s: float = 1.0,
                 batch_size: int = 200, max_buffer: int = 200_000,
                 scrubber: Scrubber | None = None) -> None:
        self._engine = engine
        self.flush_interval_s = flush_interval_s
        self.batch_size = batch_size
        self.max_buffer = max_buffer
        self.scrubber = scrubber or default_scrubber
        self._buf: deque[Pending] = deque()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()
        self.dropped = 0  # oldest rows dropped because the buffer was full
        self.rejected = 0  # rows Postgres refused (bad data), dropped one by one
        self.written = 0

    # ---- CallLog contract
    async def record(self, rec: CallRecord) -> None:
        if len(self._buf) >= self.max_buffer:
            self._buf.popleft()
            self.dropped += 1
        self._buf.append((uuid.uuid4(), rec))
        if len(self._buf) >= self.batch_size:
            self._wake.set()
        if self._task is None:
            self._ensure_task()

    async def usage(self, since: datetime) -> dict[str, list[datetime]]:
        """exposed name -> call times since ``since``; eval runs, denied and hallucinated
        calls excluded. Pending rows are flushed first so the answer is current."""
        await self.flush()
        stmt = (select(ToolCall.tool, ToolCall.ts)
                .where(ToolCall.ts >= since, ToolCall.eval_run_id.is_(None),
                       ToolCall.status.not_in(NOT_USAGE))
                .order_by(ToolCall.ts))
        out: dict[str, list[datetime]] = {}
        async with self._engine().connect() as conn:
            for tool, ts in (await conn.execute(stmt)).all():
                out.setdefault(tool, []).append(ts)
        return out

    # ---- lifecycle
    def _ensure_task(self) -> None:
        with contextlib.suppress(RuntimeError):  # no running loop: flushed by stop()/flush()
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def start(self) -> None:
        if self._task is None:
            self._ensure_task()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        try:
            await self.flush()
        except Exception:
            log.exception("call log: final flush failed", extra={"fields": {
                "count": len(self._buf)}})

    @property
    def pending(self) -> int:
        return len(self._buf)

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.flush_interval_s)
            self._wake.clear()
            try:
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("call log: flush failed, will retry", exc_info=True,
                            extra={"fields": {"count": len(self._buf)}})
                await asyncio.sleep(self.flush_interval_s)

    async def flush(self) -> int:
        """Write everything buffered now. Returns rows written. Failed batches stay queued."""
        total = 0
        async with self._flush_lock:
            while self._buf:
                batch = [self._buf.popleft()
                         for _ in range(min(self.batch_size * 5, len(self._buf)))]
                try:
                    rows = [scrub_record(r, self.scrubber, k) for k, r in batch]
                    async with self._engine().begin() as conn:
                        await conn.execute(_insert(), rows)
                except Exception as exc:
                    if not is_row_error(exc):
                        self._buf.extendleft(reversed(batch))
                        raise
                    # One bad row must not block the log: retry one by one, drop the rows
                    # Postgres still rejects. A connection error there re-queues the rest.
                    total += await self._insert_one_by_one(batch)
                    continue
                except BaseException:
                    self._buf.extendleft(reversed(batch))
                    raise
                total += len(rows)
                self.written += len(rows)
        return total

    async def _insert_one_by_one(self, batch: list[Pending]) -> int:
        written = 0
        for i, (key, rec) in enumerate(batch):
            try:
                async with self._engine().begin() as conn:
                    await conn.execute(_insert(), [scrub_record(rec, self.scrubber, key)])
            except Exception as exc:
                if not is_row_error(exc):
                    self._buf.extendleft(reversed(batch[i:]))
                    raise
                self.rejected += 1
                log.warning("call log: row rejected by Postgres, dropped", extra={"fields": {
                    "error_code": type(getattr(exc, "orig", exc)).__name__}})
                continue
            except BaseException:
                self._buf.extendleft(reversed(batch[i:]))
                raise
            written += 1
        self.written += written
        return written


async def ensure_partitions(engine: AsyncEngine, months_ahead: int, *,
                            now: datetime | None = None) -> list[str]:
    """Create monthly ``tool_call`` partitions for this month and ``months_ahead`` more,
    so the DEFAULT partition stays empty (ADR 0005 §6). Idempotent."""
    now = now or datetime.now(UTC)
    names: list[str] = []
    async with engine.begin() as conn:
        for i in range(months_ahead + 1):
            y, m = divmod(now.month - 1 + i, 12)
            month = datetime(now.year + y, m + 1, 1, tzinfo=UTC).date()
            res = await conn.execute(text("SELECT selfmcp_ensure_tool_call_partition(:d)"),
                                     {"d": month})
            names.append(str(res.scalar_one()))
        default_rows = (await conn.execute(
            text("SELECT count(*) FROM tool_call_default"))).scalar_one()
    if default_rows:
        log.warning("call log: rows in tool_call_default; a month partition was missing",
                    extra={"fields": {"count": int(default_rows)}})
    return names


class MemoryCallLog:
    """In-process ``CallLog`` with the same usage semantics (dev without Postgres)."""

    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    async def record(self, rec: CallRecord) -> None:
        self.records.append(rec)

    async def usage(self, since: datetime) -> dict[str, list[datetime]]:
        out: dict[str, list[datetime]] = {}
        for r in sorted(self.records, key=lambda r: r.ts):
            if r.eval_run_id is None and r.status not in NOT_USAGE and r.ts >= since:
                out.setdefault(r.tool, []).append(r.ts)
        return out
