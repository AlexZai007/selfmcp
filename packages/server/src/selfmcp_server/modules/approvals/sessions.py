"""Owner panel sessions (``contracts.panel.PanelSessions``; ARCH §5.4, table
``panel_session``). The cookie value is random and only its SHA-256 is stored; a passkey
sign-in starts ``fresh`` (dangerous actions allowed for 5 minutes), other methods do not.
"""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.panel import FRESH_TTL, SESSION_TTL, LoginMethod, PanelSession
from selfmcp_core.db.models.panel import PanelSessionRow

SEEN_EVERY = timedelta(minutes=1)


def cookie_hash(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _new(owner_id: UUID, method: LoginMethod, now: datetime, ip: str | None,
         user_agent: str | None, fresh: bool = True) -> tuple[str, PanelSession]:
    value = secrets.token_urlsafe(32)
    return value, PanelSession(
        id_hash=cookie_hash(value), owner_id=owner_id, method=method, created_at=now,
        expires_at=now + SESSION_TTL, csrf_secret=secrets.token_bytes(32),
        fresh_until=now + FRESH_TTL if method == "passkey" and fresh else None,
        last_seen_at=now,
        ip=ip, user_agent=(user_agent or "")[:200] or None)


class MemoryPanelSessions:
    """Single process (``SELFMCP_USE_FAKES`` / tests); refused in prod by ``register``."""

    def __init__(self, clock: Clock = system_clock) -> None:
        self.clock = clock
        self.rows: dict[bytes, PanelSession] = {}

    async def create(self, owner_id: UUID, method: LoginMethod, *, ip: str | None = None,
                     user_agent: str | None = None,
                     fresh: bool = True) -> tuple[str, PanelSession]:
        """``fresh=False``: a passkey sign-in whose key vaultd could not confirm (it was
        unreachable) starts without the dangerous-action window."""
        value, s = _new(owner_id, method, self.clock.now(), ip, user_agent, fresh)
        self.rows[s.id_hash] = s
        return value, s

    async def get(self, cookie_value: str) -> PanelSession | None:
        s = self.rows.get(cookie_hash(cookie_value)) if cookie_value else None
        return s if s is not None and s.live(self.clock.now()) else None

    async def mark_fresh(self, cookie_value: str) -> PanelSession | None:
        s = await self.get(cookie_value)
        if s is None:
            return None
        s = self.rows[s.id_hash] = dataclasses.replace(
            s, fresh_until=self.clock.now() + FRESH_TTL)
        return s

    async def revoke(self, cookie_value: str) -> None:
        s = self.rows.get(cookie_hash(cookie_value))
        if s is not None and s.revoked_at is None:
            self.rows[s.id_hash] = dataclasses.replace(s, revoked_at=self.clock.now())

    async def revoke_all(self, owner_id: UUID) -> int:
        now, n = self.clock.now(), 0
        for k, s in list(self.rows.items()):
            if s.owner_id == owner_id and s.live(now):
                self.rows[k] = dataclasses.replace(s, revoked_at=now)
                n += 1
        return n


def _session(r: PanelSessionRow) -> PanelSession:
    return PanelSession(
        id_hash=bytes(r.id_hash), owner_id=r.owner_id, method=r.method,  # type: ignore[arg-type]
        created_at=r.created_at, expires_at=r.expires_at, csrf_secret=bytes(r.csrf_secret),
        fresh_until=r.fresh_until, last_seen_at=r.last_seen_at, ip=r.ip,
        user_agent=r.user_agent, revoked_at=r.revoked_at)


class SqlPanelSessions:
    def __init__(self, sessions: Callable[[], async_sessionmaker[AsyncSession]],
                 clock: Clock = system_clock) -> None:
        self._sessions, self.clock = sessions, clock

    def _s(self) -> AsyncSession:
        return self._sessions()()

    async def create(self, owner_id: UUID, method: LoginMethod, *, ip: str | None = None,
                     user_agent: str | None = None,
                     fresh: bool = True) -> tuple[str, PanelSession]:
        """``fresh=False``: a passkey sign-in whose key vaultd could not confirm (it was
        unreachable) starts without the dangerous-action window."""
        value, ps = _new(owner_id, method, self.clock.now(), ip, user_agent, fresh)
        async with self._s() as s:
            s.add(PanelSessionRow(
                id_hash=ps.id_hash, owner_id=owner_id, method=method,
                csrf_secret=ps.csrf_secret, created_at=ps.created_at,
                expires_at=ps.expires_at, fresh_until=ps.fresh_until,
                last_seen_at=ps.last_seen_at, ip=ps.ip, user_agent=ps.user_agent))
            await s.commit()
        return value, ps

    async def get(self, cookie_value: str) -> PanelSession | None:
        if not cookie_value:
            return None
        now = self.clock.now()
        async with self._s() as s:
            r = await s.get(PanelSessionRow, cookie_hash(cookie_value))
            if r is None:
                return None
            ps = _session(r)
            if not ps.live(now):
                return None
            if ps.last_seen_at is None or now - ps.last_seen_at >= SEEN_EVERY:
                r.last_seen_at = now
                await s.commit()
                ps = dataclasses.replace(ps, last_seen_at=now)
            return ps

    async def _update(self, *conds: Any, **values: Any) -> int:
        async with self._s() as s:
            res = await s.execute(update(PanelSessionRow).where(*conds).values(**values)
                                  .returning(PanelSessionRow.id_hash))
            n = len(res.all())
            await s.commit()
            return n

    async def mark_fresh(self, cookie_value: str) -> PanelSession | None:
        now = self.clock.now()
        await self._update(PanelSessionRow.id_hash == cookie_hash(cookie_value),
                           PanelSessionRow.revoked_at.is_(None),
                           PanelSessionRow.expires_at > now, fresh_until=now + FRESH_TTL)
        return await self.get(cookie_value)

    async def revoke(self, cookie_value: str) -> None:
        await self._update(PanelSessionRow.id_hash == cookie_hash(cookie_value),
                           PanelSessionRow.revoked_at.is_(None), revoked_at=self.clock.now())

    async def revoke_all(self, owner_id: UUID) -> int:
        now = self.clock.now()
        return await self._update(PanelSessionRow.owner_id == owner_id,
                                  PanelSessionRow.revoked_at.is_(None),
                                  PanelSessionRow.expires_at > now, revoked_at=now)


__all__ = ["MemoryPanelSessions", "SqlPanelSessions", "cookie_hash"]
