"""Owner Inbox for notices (``contracts.inbox.Inbox``) over ``inbox_item``, or in memory.

Drafts and update proposals keep their own tables; this holds what has no other home, e.g.
"a draft is about to expire" and "a draft expired unsent" (ARCH §7.2, §7.3). Bodies are
core-written ids and titles, scrubbed again on the way in.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.inbox import InboxItem, InboxKind, InboxStatus
from selfmcp_core.db.models.panel import InboxItemRow
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.calllog.pgsafe import safe_json


class MemoryInbox:
    def __init__(self, *, clock: Clock = system_clock) -> None:
        self.clock = clock
        self.items: dict[str, InboxItem] = {}

    async def add(self, item: InboxItem) -> InboxItem:
        for old in self.items.values():
            if (item.dedupe_key is not None and old.dedupe_key == item.dedupe_key
                    and old.status == "pending"):
                return old
        item = replace(item, body=default_scrubber.scrub_obj(dict(item.body)))
        self.items[item.id] = item
        return item

    async def get(self, item_id: str) -> InboxItem | None:
        return self.items.get(item_id)

    async def list(self, *, status: InboxStatus | None = "pending",
                   kinds: Sequence[InboxKind] | None = None,
                   limit: int = 50) -> Sequence[InboxItem]:
        rows = [i for i in self.items.values()
                if (status is None or i.status == status) and (not kinds or i.kind in kinds)]
        return sorted(rows, key=lambda i: i.created_at, reverse=True)[:limit]

    async def resolve(self, item_id: str, status: InboxStatus, *, via: str,
                      expect: InboxStatus = "pending") -> bool:
        item = self.items.get(item_id)
        if item is None or item.status != expect:
            return False
        self.items[item_id] = replace(item, status=status, decided_at=self.clock.now(),
                                      decided_via=via)
        return True

    async def count_pending(self) -> int:
        return sum(1 for i in self.items.values() if i.status == "pending")


def _item(r: Any) -> InboxItem:
    return InboxItem(id=r.id, kind=r.kind, topic=r.topic, status=r.status,
                     created_at=r.created_at, expires_at=r.expires_at,
                     upstream_id=r.upstream_id, principal_id=r.principal_id or "owner",
                     connection_id=r.connection_id, body=dict(r.body_json or {}),
                     dedupe_key=r.dedupe_key, decided_at=r.decided_at,
                     decided_via=r.decided_via)


class PgInbox:
    def __init__(self, engine: Callable[[], AsyncEngine], *,
                 clock: Clock = system_clock) -> None:
        self._engine = engine
        self.clock = clock

    async def add(self, item: InboxItem) -> InboxItem:
        """Insert; the pending item with the same ``dedupe_key`` wins (partial unique
        index), so two processes file one notice."""
        values = dict(
            id=item.id, kind=item.kind, topic=item.topic, status=item.status,
            upstream_id=item.upstream_id, principal_id=item.principal_id,
            connection_id=item.connection_id,
            body_json=safe_json(default_scrubber.scrub_obj(dict(item.body))),
            dedupe_key=item.dedupe_key, created_at=item.created_at,
            expires_at=item.expires_at)
        stmt = insert(InboxItemRow).values(**values).on_conflict_do_nothing()
        async with self._engine().begin() as conn:
            await conn.execute(stmt)
            cond = [InboxItemRow.id == item.id]
            if item.dedupe_key is not None:
                cond = [InboxItemRow.dedupe_key == item.dedupe_key,
                        InboxItemRow.status == "pending"]
            row = (await conn.execute(select(InboxItemRow.__table__).where(*cond))).first()
        return _item(row) if row is not None else item

    async def get(self, item_id: str) -> InboxItem | None:
        async with self._engine().connect() as conn:
            row = (await conn.execute(select(InboxItemRow.__table__).where(
                InboxItemRow.id == item_id))).first()
        return _item(row) if row is not None else None

    async def list(self, *, status: InboxStatus | None = "pending",
                   kinds: Sequence[InboxKind] | None = None,
                   limit: int = 50) -> Sequence[InboxItem]:
        stmt = select(InboxItemRow.__table__).order_by(
            InboxItemRow.created_at.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(InboxItemRow.status == status)
        if kinds:
            stmt = stmt.where(InboxItemRow.kind.in_(list(kinds)))
        async with self._engine().connect() as conn:
            return [_item(r) for r in (await conn.execute(stmt)).all()]

    async def resolve(self, item_id: str, status: InboxStatus, *, via: str,
                      expect: InboxStatus = "pending") -> bool:
        stmt = (update(InboxItemRow)
                .where(InboxItemRow.id == item_id, InboxItemRow.status == expect)
                .values(status=status, decided_at=self.clock.now(), decided_via=via)
                .returning(InboxItemRow.id))
        async with self._engine().begin() as conn:
            return (await conn.execute(stmt)).first() is not None

    async def count_pending(self) -> int:
        stmt = select(func.count()).select_from(InboxItemRow).where(
            InboxItemRow.status == "pending")
        async with self._engine().connect() as conn:
            return int((await conn.execute(stmt)).scalar_one())
