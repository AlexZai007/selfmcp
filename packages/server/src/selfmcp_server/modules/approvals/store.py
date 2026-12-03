"""Rows behind approvals: the ``approval`` table (one challenge and what became of it).

``verified`` and ``used`` are compare-and-set, which is what makes an approval single use
across processes (web and worker share Postgres).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.db.models.panel import ApprovalRow

SessionSource = Callable[[], async_sessionmaker[AsyncSession]]


@dataclass(frozen=True)
class ApprovalRec:
    id: str
    action: str
    target: str
    nonce: bytes = field(repr=False)
    challenge: bytes = field(repr=False)
    methods: tuple[str, ...]
    created_at: datetime
    expires_at: datetime
    field: str | None = None
    draft_id: str | None = None
    failures: int = 0
    verified_at: datetime | None = None
    method: str | None = None
    credential_id: bytes | None = None
    used_at: datetime | None = None
    ip: str | None = None


class ApprovalStore(Protocol):
    async def insert(self, rec: ApprovalRec) -> None: ...
    async def get(self, challenge_id: str) -> ApprovalRec | None: ...
    async def fail(self, challenge_id: str) -> int: ...  # atomic +1, returns the new count
    # Reserve one proof attempt before it is checked: atomic +1 only while the challenge
    # is live and below ``max_failures``. False = no attempt left. ``release`` gives the
    # reservation back (the proof verified, or the check never ran).
    async def attempt(self, challenge_id: str, *, now: datetime,
                      max_failures: int) -> bool: ...
    async def release(self, challenge_id: str) -> None: ...
    async def verify(self, challenge_id: str, *, now: datetime, max_failures: int,
                     method: str, credential_id: bytes | None) -> bool: ...  # CAS
    async def use(self, challenge_id: str, *, now: datetime,
                  verified_after: datetime) -> bool: ...  # CAS
    async def gc(self, before: datetime) -> int: ...


class MemoryApprovalStore:
    def __init__(self) -> None:
        self.rows: dict[str, ApprovalRec] = {}

    async def insert(self, rec: ApprovalRec) -> None:
        self.rows[rec.id] = rec

    async def get(self, challenge_id: str) -> ApprovalRec | None:
        return self.rows.get(challenge_id)

    async def fail(self, challenge_id: str) -> int:
        r = self.rows.get(challenge_id)
        if r is None:
            return 0
        r = self.rows[challenge_id] = dataclasses.replace(r, failures=r.failures + 1)
        return r.failures

    async def attempt(self, challenge_id: str, *, now: datetime, max_failures: int) -> bool:
        r = self.rows.get(challenge_id)
        if (r is None or r.verified_at is not None or now >= r.expires_at
                or r.failures >= max_failures):
            return False
        self.rows[challenge_id] = dataclasses.replace(r, failures=r.failures + 1)
        return True

    async def release(self, challenge_id: str) -> None:
        r = self.rows.get(challenge_id)
        if r is not None and r.failures > 0:
            self.rows[challenge_id] = dataclasses.replace(r, failures=r.failures - 1)

    async def verify(self, challenge_id: str, *, now: datetime, max_failures: int,
                     method: str, credential_id: bytes | None) -> bool:
        r = self.rows.get(challenge_id)
        if (r is None or r.verified_at is not None or now >= r.expires_at
                or r.failures >= max_failures):
            return False
        self.rows[challenge_id] = dataclasses.replace(
            r, verified_at=now, method=method, credential_id=credential_id)
        return True

    async def use(self, challenge_id: str, *, now: datetime,
                  verified_after: datetime) -> bool:
        r = self.rows.get(challenge_id)
        if (r is None or r.verified_at is None or r.used_at is not None
                or r.verified_at <= verified_after):
            return False
        self.rows[challenge_id] = dataclasses.replace(r, used_at=now)
        return True

    async def gc(self, before: datetime) -> int:
        old = [k for k, r in self.rows.items() if r.expires_at < before]
        for k in old:
            del self.rows[k]
        return len(old)


def _rec(r: ApprovalRow) -> ApprovalRec:
    return ApprovalRec(
        id=r.id, action=r.action, target=r.target, nonce=bytes(r.nonce),
        challenge=bytes(r.challenge), methods=tuple(r.methods or ()),
        created_at=r.created_at, expires_at=r.expires_at, field=r.field,
        draft_id=r.draft_id, failures=r.failures, verified_at=r.verified_at,
        method=r.method,
        credential_id=bytes(r.credential_id) if r.credential_id is not None else None,
        used_at=r.used_at, ip=r.ip)


class SqlApprovalStore:
    def __init__(self, sessions: SessionSource) -> None:
        self._sessions = sessions

    def _s(self) -> AsyncSession:
        return self._sessions()()

    async def insert(self, rec: ApprovalRec) -> None:
        async with self._s() as s:
            s.add(ApprovalRow(
                id=rec.id, action=rec.action, target=rec.target, field=rec.field,
                draft_id=rec.draft_id, nonce=rec.nonce, challenge=rec.challenge,
                methods=list(rec.methods), created_at=rec.created_at,
                expires_at=rec.expires_at, ip=rec.ip))
            await s.commit()

    async def get(self, challenge_id: str) -> ApprovalRec | None:
        async with self._s() as s:
            r = await s.get(ApprovalRow, challenge_id)
            return _rec(r) if r is not None else None

    async def fail(self, challenge_id: str) -> int:
        stmt = (update(ApprovalRow).where(ApprovalRow.id == challenge_id)
                .values(failures=ApprovalRow.failures + 1).returning(ApprovalRow.failures))
        async with self._s() as s:
            n = (await s.execute(stmt)).scalar_one_or_none()
            await s.commit()
            return int(n or 0)

    async def attempt(self, challenge_id: str, *, now: datetime, max_failures: int) -> bool:
        stmt = (update(ApprovalRow)
                .where(ApprovalRow.id == challenge_id, ApprovalRow.verified_at.is_(None),
                       ApprovalRow.expires_at > now, ApprovalRow.failures < max_failures)
                .values(failures=ApprovalRow.failures + 1).returning(ApprovalRow.id))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def release(self, challenge_id: str) -> None:
        stmt = (update(ApprovalRow)
                .where(ApprovalRow.id == challenge_id, ApprovalRow.failures > 0)
                .values(failures=ApprovalRow.failures - 1))
        async with self._s() as s:
            await s.execute(stmt)
            await s.commit()

    async def verify(self, challenge_id: str, *, now: datetime, max_failures: int,
                     method: str, credential_id: bytes | None) -> bool:
        stmt = (update(ApprovalRow)
                .where(ApprovalRow.id == challenge_id, ApprovalRow.verified_at.is_(None),
                       ApprovalRow.expires_at > now, ApprovalRow.failures < max_failures)
                .values(verified_at=now, method=method, credential_id=credential_id)
                .returning(ApprovalRow.id))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def use(self, challenge_id: str, *, now: datetime,
                  verified_after: datetime) -> bool:
        stmt = (update(ApprovalRow)
                .where(ApprovalRow.id == challenge_id, ApprovalRow.used_at.is_(None),
                       ApprovalRow.verified_at.is_not(None),
                       ApprovalRow.verified_at > verified_after)
                .values(used_at=now).returning(ApprovalRow.id))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def gc(self, before: datetime) -> int:
        async with self._s() as s:
            res = await s.execute(delete(ApprovalRow).where(ApprovalRow.expires_at < before)
                                  .returning(ApprovalRow.id))
            n = len(res.all())
            await s.commit()
            return n


__all__ = ["ApprovalRec", "ApprovalStore", "MemoryApprovalStore", "SqlApprovalStore"]
