"""Draft persistence: Postgres ``outbox`` table or in-memory (dev without a DB).

``idempotency_key`` is ``<dedupe digest>.<draft id>``: unique per draft, and the digest
prefix finds a still-pending draft of the same connection, tool and arguments.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, Protocol

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.db.models import (
    ClientConnection,
    OutboxDraft,
    ShareLinkRow,
    SpaceRow,
    ToolCatalog,
)
from selfmcp_server.calllog.pgsafe import safe_json

Notice = Literal["expiring", "expired"]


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
    # M3 (migration 0005)
    upstream_id: str | None = None
    principal_id: str = "owner"
    def_hash: str | None = None
    title: str | None = None
    key_id: str = "outbox.key"
    tainted: bool = False
    approval_id: str | None = None
    approval_method: str | None = None
    attempts: int = 0
    sending_at: datetime | None = None
    sent_at: datetime | None = None
    expiring_notified_at: datetime | None = None
    expired_notified_at: datetime | None = None
    # M7 (migration 0011): the share link of a guest draft; revoke rejects by it (G22)
    link_id: uuid.UUID | None = None


Rows = list[DraftRow]  # the stores have a ``list`` method, which shadows the builtin


def dedupe_prefix(idempotency_key: str) -> str:
    return idempotency_key.split(".", 1)[0] + "."


class DraftStore(Protocol):
    async def insert(self, row: DraftRow, *, dedupe: bool = False,
                     now: datetime | None = None) -> DraftRow:
        """Insert, or with ``dedupe`` return the live pending draft of the same connection
        with the same digest prefix (atomic: two equal calls make one draft)."""
        ...
    async def get(self, draft_id: str) -> DraftRow | None: ...
    async def list(self, status: str | None, limit: int) -> Rows: ...
    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None,
                         approval_id: str | None = None, approval_method: str | None = None,
                         sending_at: datetime | None = None,
                         sent_at: datetime | None = None) -> bool: ...
    async def expire_due(self, now: datetime, limit: int = 200) -> Rows: ...
    async def expiring(self, now: datetime, until: datetime,
                       limit: int = 200) -> Rows: ...  # pending, not notified
    async def expired_unnotified(self, limit: int = 200) -> Rows: ...
    async def stale_sending(self, before: datetime, limit: int = 200) -> Rows: ...
    async def mark_notified(self, draft_id: str, notice: Notice, at: datetime) -> bool: ...
    async def settle_interrupted(self, draft_id: str, to_status: str,
                                 result: dict[str, Any], sent_at: datetime | None) -> bool:
        """``failed``/``interrupted`` -> the real outcome of a send that finished late."""
        ...
    async def connection_revoked(self, connection_id: uuid.UUID) -> bool: ...
    async def pending_of(self, connection_id: uuid.UUID, limit: int = 200) -> Rows: ...
    async def pending_revoked(self, limit: int = 200) -> Rows: ...  # of revoked connections
    async def link_active(self, link_id: uuid.UUID, now: datetime) -> bool:
        """A guest draft's share link is still live (not revoked, not expired, space not
        archived). Checked again at approve time (G22, defence in depth)."""
        ...


def _interrupted(result: dict[str, Any] | None) -> bool:
    return isinstance(result, dict) and result.get("code") == "interrupted"


class MemoryDraftStore:
    def __init__(self) -> None:
        self.rows: dict[str, DraftRow] = {}
        self.revoked: set[uuid.UUID] = set()  # connections revoked (tests set this)
        self.dead_links: set[uuid.UUID] = set()  # share links revoked (tests set this)

    async def link_active(self, link_id: uuid.UUID, now: datetime) -> bool:
        return link_id not in self.dead_links

    async def settle_interrupted(self, draft_id: str, to_status: str,
                                 result: dict[str, Any], sent_at: datetime | None) -> bool:
        row = self.rows.get(draft_id)
        if row is None or row.status != "failed" or not _interrupted(row.result):
            return False
        row.status, row.result = to_status, result
        if sent_at is not None:
            row.sent_at = sent_at
        return True

    async def connection_revoked(self, connection_id: uuid.UUID) -> bool:
        return connection_id in self.revoked

    async def pending_of(self, connection_id: uuid.UUID, limit: int = 200) -> Rows:
        return [replace(r) for r in self.rows.values()
                if r.status == "pending" and r.connection_id == connection_id][:limit]

    async def pending_revoked(self, limit: int = 200) -> Rows:
        return [replace(r) for r in self.rows.values()
                if r.status == "pending" and r.connection_id in self.revoked][:limit]

    async def insert(self, row: DraftRow, *, dedupe: bool = False,
                     now: datetime | None = None) -> DraftRow:
        if dedupe:
            prefix = dedupe_prefix(row.idempotency_key)
            for old in self.rows.values():
                if (old.status == "pending" and old.connection_id == row.connection_id
                        and old.idempotency_key.startswith(prefix)
                        and (now is None or old.expires_at > now)):
                    return replace(old)
        self.rows[row.id] = row
        return replace(row)

    async def get(self, draft_id: str) -> DraftRow | None:
        row = self.rows.get(draft_id)
        return replace(row) if row else None

    async def list(self, status: str | None, limit: int) -> Rows:
        rows = [r for r in self.rows.values() if status is None or r.status == status]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)[:limit]

    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None,
                         approval_id: str | None = None, approval_method: str | None = None,
                         sending_at: datetime | None = None,
                         sent_at: datetime | None = None) -> bool:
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
        if approval_id is not None:
            row.approval_id = approval_id
        if approval_method is not None:
            row.approval_method = approval_method
        if sending_at is not None:
            row.sending_at, row.attempts = sending_at, row.attempts + 1
        if sent_at is not None:
            row.sent_at = sent_at
        return True

    async def expire_due(self, now: datetime, limit: int = 200) -> Rows:
        out: Rows = []
        for row in tuple(self.rows.values()):
            if row.status == "pending" and row.expires_at <= now and len(out) < limit:
                row.status = "expired"
                out.append(replace(row))
        return out

    async def expiring(self, now: datetime, until: datetime,
                       limit: int = 200) -> Rows:
        return [replace(r) for r in self.rows.values()
                if r.status == "pending" and now < r.expires_at <= until
                and r.expiring_notified_at is None][:limit]

    async def expired_unnotified(self, limit: int = 200) -> Rows:
        return [replace(r) for r in self.rows.values()
                if r.status == "expired" and r.expired_notified_at is None][:limit]

    async def stale_sending(self, before: datetime, limit: int = 200) -> Rows:
        return [replace(r) for r in self.rows.values() if r.status == "sending"
                and (r.sending_at or r.decided_at or r.created_at) <= before][:limit]

    async def mark_notified(self, draft_id: str, notice: Notice, at: datetime) -> bool:
        row = self.rows.get(draft_id)
        field = f"{notice}_notified_at"
        if row is None or getattr(row, field) is not None:
            return False
        setattr(row, field, at)
        return True


class PgDraftStore:
    def __init__(self, engine: Any) -> None:
        self._engine = engine  # callable returning AsyncEngine (lazy)

    def _e(self) -> AsyncEngine:
        e: AsyncEngine = self._engine()
        return e

    @staticmethod
    def _values(row: DraftRow) -> dict[str, Any]:
        return dict(
            id=row.id, created_at=row.created_at, client_connection_id=row.connection_id,
            catalog_id=row.catalog_id, args_ciphertext=row.args_ct,
            preview_ciphertext=row.preview_ct, status=row.status,
            idempotency_key=row.idempotency_key, expires_at=row.expires_at,
            upstream_id=row.upstream_id, principal_id=row.principal_id,
            exposed_name=row.exposed_name, def_hash=row.def_hash, title=row.title,
            key_id=row.key_id, tainted=row.tainted, link_id=row.link_id)

    async def insert(self, row: DraftRow, *, dedupe: bool = False,
                     now: datetime | None = None) -> DraftRow:
        async with self._e().begin() as conn:
            if dedupe:
                prefix = dedupe_prefix(row.idempotency_key)
                # Serialise equal drafts: the lock is held until this transaction ends.
                await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                                   {"k": "outbox:" + prefix})
                cond = [OutboxDraft.status == "pending",
                        OutboxDraft.idempotency_key.startswith(prefix, autoescape=True),
                        OutboxDraft.client_connection_id == row.connection_id
                        if row.connection_id is not None
                        else OutboxDraft.client_connection_id.is_(None)]
                if now is not None:
                    cond.append(OutboxDraft.expires_at > now)
                old = (await conn.execute(self._select().where(*cond).limit(1))).first()
                if old is not None:
                    return self._row(old)
            await conn.execute(insert(OutboxDraft).values(**self._values(row)))
        return replace(row)

    _COLS = (OutboxDraft.id, OutboxDraft.catalog_id, OutboxDraft.exposed_name,
             OutboxDraft.client_connection_id, OutboxDraft.args_ciphertext,
             OutboxDraft.preview_ciphertext, OutboxDraft.status, OutboxDraft.created_at,
             OutboxDraft.expires_at, OutboxDraft.idempotency_key, OutboxDraft.decided_by,
             OutboxDraft.decided_at, OutboxDraft.result_json, OutboxDraft.upstream_id,
             OutboxDraft.principal_id, OutboxDraft.def_hash, OutboxDraft.title,
             OutboxDraft.key_id, OutboxDraft.tainted, OutboxDraft.approval_id,
             OutboxDraft.approval_method, OutboxDraft.attempts, OutboxDraft.sending_at,
             OutboxDraft.sent_at, OutboxDraft.expiring_notified_at,
             OutboxDraft.expired_notified_at, OutboxDraft.link_id)

    def _select(self) -> Any:
        # M1 rows have no ``exposed_name`` of their own: fall back to the catalog's.
        return select(*self._COLS, ToolCatalog.exposed_name.label("catalog_name")).join(
            ToolCatalog, ToolCatalog.id == OutboxDraft.catalog_id, isouter=True)

    @staticmethod
    def _row(r: Any) -> DraftRow:
        return DraftRow(
            id=r.id, catalog_id=r.catalog_id,
            exposed_name=r.exposed_name or getattr(r, "catalog_name", None) or "",
            connection_id=r.client_connection_id, args_ct=r.args_ciphertext,
            preview_ct=r.preview_ciphertext, status=r.status, created_at=r.created_at,
            expires_at=r.expires_at, idempotency_key=r.idempotency_key,
            decided_by=r.decided_by, decided_at=r.decided_at, result=r.result_json,
            upstream_id=r.upstream_id, principal_id=r.principal_id or "owner",
            def_hash=r.def_hash, title=r.title, key_id=r.key_id or "outbox.key",
            tainted=bool(r.tainted), approval_id=r.approval_id,
            approval_method=r.approval_method, attempts=r.attempts or 0,
            sending_at=r.sending_at, sent_at=r.sent_at,
            expiring_notified_at=r.expiring_notified_at,
            expired_notified_at=r.expired_notified_at, link_id=r.link_id)

    async def _rows(self, stmt: Any) -> Rows:
        async with self._e().connect() as conn:
            return [self._row(r) for r in (await conn.execute(stmt)).all()]

    async def get(self, draft_id: str) -> DraftRow | None:
        rows = await self._rows(self._select().where(OutboxDraft.id == draft_id))
        return rows[0] if rows else None

    async def list(self, status: str | None, limit: int) -> Rows:
        stmt = self._select().order_by(OutboxDraft.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(OutboxDraft.status == status)
        return await self._rows(stmt)

    async def transition(self, draft_id: str, from_status: str, to_status: str, *,
                         decided_by: str | None = None, decided_at: datetime | None = None,
                         result: dict[str, Any] | None = None,
                         not_expired_at: datetime | None = None,
                         approval_id: str | None = None, approval_method: str | None = None,
                         sending_at: datetime | None = None,
                         sent_at: datetime | None = None) -> bool:
        values: dict[str, Any] = {"status": to_status}
        if decided_by is not None:
            values.update(decided_by=decided_by, decided_at=decided_at)
        if result is not None:
            values["result_json"] = safe_json(result)
        if approval_id is not None:
            values["approval_id"] = approval_id
        if approval_method is not None:
            values["approval_method"] = approval_method
        if sending_at is not None:
            values.update(sending_at=sending_at, attempts=OutboxDraft.attempts + 1)
        if sent_at is not None:
            values["sent_at"] = sent_at
        cond = [OutboxDraft.id == draft_id, OutboxDraft.status == from_status]
        if not_expired_at is not None:  # expiry checked in the same atomic UPDATE
            cond.append(OutboxDraft.expires_at > not_expired_at)
        stmt = update(OutboxDraft).where(*cond).values(**values).returning(OutboxDraft.id)
        async with self._e().begin() as conn:
            return (await conn.execute(stmt)).first() is not None

    async def expire_due(self, now: datetime, limit: int = 200) -> Rows:
        due = (select(OutboxDraft.id).where(OutboxDraft.status == "pending",
                                            OutboxDraft.expires_at <= now)
               .limit(limit).with_for_update(skip_locked=True))
        stmt = (update(OutboxDraft).where(OutboxDraft.id.in_(due),
                                          OutboxDraft.status == "pending")
                .values(status="expired").returning(OutboxDraft.id))
        async with self._e().begin() as conn:
            ids = [r[0] for r in (await conn.execute(stmt)).all()]
        if not ids:
            return []
        return await self._rows(self._select().where(OutboxDraft.id.in_(ids)))

    async def expiring(self, now: datetime, until: datetime,
                       limit: int = 200) -> Rows:
        return await self._rows(self._select().where(
            OutboxDraft.status == "pending", OutboxDraft.expires_at > now,
            OutboxDraft.expires_at <= until,
            OutboxDraft.expiring_notified_at.is_(None)).limit(limit))

    async def expired_unnotified(self, limit: int = 200) -> Rows:
        return await self._rows(self._select().where(
            OutboxDraft.status == "expired",
            OutboxDraft.expired_notified_at.is_(None)).limit(limit))

    async def stale_sending(self, before: datetime, limit: int = 200) -> Rows:
        started = func.coalesce(OutboxDraft.sending_at, OutboxDraft.decided_at,
                                OutboxDraft.created_at)
        return await self._rows(self._select().where(
            OutboxDraft.status == "sending", started <= before).limit(limit))

    async def mark_notified(self, draft_id: str, notice: Notice, at: datetime) -> bool:
        col = (OutboxDraft.expiring_notified_at if notice == "expiring"
               else OutboxDraft.expired_notified_at)
        stmt = (update(OutboxDraft).where(OutboxDraft.id == draft_id, col.is_(None))
                .values({col.key: at}).returning(OutboxDraft.id))
        async with self._e().begin() as conn:
            return (await conn.execute(stmt)).first() is not None

    async def settle_interrupted(self, draft_id: str, to_status: str,
                                 result: dict[str, Any], sent_at: datetime | None) -> bool:
        values: dict[str, Any] = {"status": to_status, "result_json": safe_json(result)}
        if sent_at is not None:
            values["sent_at"] = sent_at
        stmt = (update(OutboxDraft).where(
            OutboxDraft.id == draft_id, OutboxDraft.status == "failed",
            OutboxDraft.result_json["code"].astext == "interrupted")
            .values(**values).returning(OutboxDraft.id))
        async with self._e().begin() as conn:
            return (await conn.execute(stmt)).first() is not None

    async def connection_revoked(self, connection_id: uuid.UUID) -> bool:
        """True only for a known, revoked connection: a principal without a row (legacy
        static token) has nothing to revoke."""
        async with self._e().connect() as conn:
            row = (await conn.execute(select(ClientConnection.revoked_at).where(
                ClientConnection.id == connection_id))).first()
        return row is not None and row[0] is not None

    async def pending_of(self, connection_id: uuid.UUID, limit: int = 200) -> Rows:
        return await self._rows(self._select().where(
            OutboxDraft.status == "pending",
            OutboxDraft.client_connection_id == connection_id).limit(limit))

    async def pending_revoked(self, limit: int = 200) -> Rows:
        revoked = select(ClientConnection.id).where(ClientConnection.revoked_at.is_not(None))
        return await self._rows(self._select().where(
            OutboxDraft.status == "pending",
            OutboxDraft.client_connection_id.in_(revoked)).limit(limit))

    async def link_active(self, link_id: uuid.UUID, now: datetime) -> bool:
        async with self._e().connect() as conn:
            row = (await conn.execute(
                select(ShareLinkRow.id).join(SpaceRow, SpaceRow.id == ShareLinkRow.space_id)
                .where(ShareLinkRow.id == link_id, ShareLinkRow.revoked_at.is_(None),
                       ShareLinkRow.expires_at > now, SpaceRow.archived_at.is_(None))
            )).first()
        return row is not None
