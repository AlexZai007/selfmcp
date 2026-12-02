"""Draft persistence: Postgres ``outbox`` table or in-memory (dev without a DB)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.db.models import OutboxDraft, ToolCatalog
from selfmcp_server.calllog.pgsafe import safe_json


@dataclass
class DraftRow:
    id: str
    catalog_id: int
    exposed_name: str
    connection_id: uuid.UUID | None
    args_ct: bytes
    preview_ct: bytes | None
    status: str
    created_at: datetime
    expires_at: datetime
    idempotency_key: str
    decided_by: str | None = None
    decided_at: datetime | None = None
    result: dict[str, Any] | None = None


class DraftStore(Protocol):
    async def insert(self, row: DraftRow) -> None: ...
    async def get(self, draft_id: str) -> DraftRow | None: ...
    async def list(self, status: str | None, limit: int) -> list[DraftRow]: ...
    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None) -> bool: ...


class MemoryDraftStore:
    def __init__(self) -> None:
        self.rows: dict[str, DraftRow] = {}

    async def insert(self, row: DraftRow) -> None:
        self.rows[row.id] = row

    async def get(self, draft_id: str) -> DraftRow | None:
        row = self.rows.get(draft_id)
        return replace(row) if row else None

    async def list(self, status: str | None, limit: int) -> list[DraftRow]:
        rows = [r for r in self.rows.values() if status is None or r.status == status]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)[:limit]

    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None) -> bool:
        row = self.rows.get(draft_id)
        if row is None or row.status != from_status:
            return False
        if not_expired_at is not None and row.expires_at <= not_expired_at:
            return False
        row.status = to_status
        if decided_by is not None:
            row.decided_by, row.decided_at = decided_by, decided_at
        if result is not None:
            row.result = result
        return True


class PgDraftStore:
    def __init__(self, engine: Any) -> None:
        self._engine = engine  # callable returning AsyncEngine (lazy)

    def _e(self) -> AsyncEngine:
        e: AsyncEngine = self._engine()
        return e

    async def insert(self, row: DraftRow) -> None:
        async with self._e().begin() as conn:
            await conn.execute(insert(OutboxDraft).values(
                id=row.id, created_at=row.created_at, client_connection_id=row.connection_id,
                catalog_id=row.catalog_id, args_ciphertext=row.args_ct,
                preview_ciphertext=row.preview_ct, status=row.status,
                idempotency_key=row.idempotency_key, expires_at=row.expires_at))

    def _select(self) -> Any:
        return select(OutboxDraft, ToolCatalog.exposed_name).join(
            ToolCatalog, ToolCatalog.id == OutboxDraft.catalog_id, isouter=True)

    @staticmethod
    def _row(d: OutboxDraft, exposed: str | None) -> DraftRow:
        return DraftRow(id=d.id, catalog_id=d.catalog_id, exposed_name=exposed or "",
                        connection_id=d.client_connection_id, args_ct=d.args_ciphertext,
                        preview_ct=d.preview_ciphertext, status=d.status,
                        created_at=d.created_at, expires_at=d.expires_at,
                        idempotency_key=d.idempotency_key, decided_by=d.decided_by,
                        decided_at=d.decided_at, result=d.result_json)

    async def get(self, draft_id: str) -> DraftRow | None:
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(self._e()) as s:
            res = (await s.execute(self._select().where(OutboxDraft.id == draft_id))).first()
            return self._row(res[0], res[1]) if res else None

    async def list(self, status: str | None, limit: int) -> list[DraftRow]:
        from sqlalchemy.ext.asyncio import AsyncSession

        stmt = self._select().order_by(OutboxDraft.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(OutboxDraft.status == status)
        async with AsyncSession(self._e()) as s:
            return [self._row(d, e) for d, e in (await s.execute(stmt)).all()]

    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None) -> bool:
        values: dict[str, Any] = {"status": to_status}
        if decided_by is not None:
            values.update(decided_by=decided_by, decided_at=decided_at)
        if result is not None:
            values["result_json"] = safe_json(result)
        cond = [OutboxDraft.id == draft_id, OutboxDraft.status == from_status]
        if not_expired_at is not None:  # expiry checked in the same atomic UPDATE
            cond.append(OutboxDraft.expires_at > not_expired_at)
        stmt = update(OutboxDraft).where(*cond).values(**values).returning(OutboxDraft.id)
        async with self._e().begin() as conn:
            return (await conn.execute(stmt)).first() is not None
