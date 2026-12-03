"""Device registry (ARCH §5.5, ADR 0018 #3, ADR 0020 #28-#31). Implements
``contracts.devices.DeviceRegistry`` plus the connection bookkeeping consent needs.

Devices are created only from owner-authenticated flows (consent, server CLI, installer
wizard) and referenced by id everywhere. Revoking a device revokes all its connections.
The registry also writes the v3 identity columns of ``client_connection``
(``device_id``, ``principal_id``, ``client_verified``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import OWNER_PRINCIPAL_ID
from selfmcp_core.contracts.devices import DeviceFact, DeviceView, FactReport
from selfmcp_core.contracts.types import DeviceKind, FactSource
from selfmcp_core.db.models.auth import ClientConnection
from selfmcp_core.db.models.devices import Device, DeviceFactRow
from selfmcp_server.devices.facts import CLOSED_VALUES, clean_facts, valid_device_name

if TYPE_CHECKING:
    from selfmcp_server.auth.service import AuthService

DEVICE_KINDS: tuple[DeviceKind, ...] = ("computer", "account_surface", "cloud_session")
APPROVALS = ("passkey", "totp", "cli", "wizard")
ACCOUNT_SURFACE_NAME = "claude.ai account"


class DeviceError(ValueError):
    pass


@dataclass(frozen=True)
class ConnIdentity:
    """Identity columns of one ``client_connection`` (credential side, never client input)."""

    principal_id: str = OWNER_PRINCIPAL_ID
    client_verified: bool = False
    device_id: uuid.UUID | None = None


@dataclass(frozen=True)
class ConnSummary:
    id: uuid.UUID
    label: str
    family: str
    oauth_client_id: uuid.UUID | None
    device_id: uuid.UUID | None
    created_at: datetime
    last_used_at: datetime | None
    revoked: bool


class DeviceRegistryExt(Protocol):
    """``DeviceRegistry`` + connection bookkeeping (both implementations below)."""

    async def get(self, device_id: uuid.UUID) -> DeviceView | None: ...
    async def list(self, principal_id: str, *,
                   include_revoked: bool = False) -> Sequence[DeviceView]: ...
    async def add(self, *, principal_id: str, name: str, kind: DeviceKind,
                  os: str | None = None, approved_by: str) -> DeviceView: ...
    async def rename(self, device_id: uuid.UUID, name: str) -> DeviceView: ...
    async def revoke(self, device_id: uuid.UUID) -> int: ...
    async def report_facts(self, device_id: uuid.UUID,
                           facts: Mapping[str, Sequence[str] | str], *,
                           source: FactSource) -> FactReport: ...
    async def bind_connection(self, conn_id: uuid.UUID, ident: ConnIdentity) -> bool: ...
    async def connection_identity(self, conn_id: uuid.UUID) -> ConnIdentity | None: ...
    async def connections(self) -> Sequence[ConnSummary]: ...


def _check_os(os: str | None) -> str | None:
    if os is None:
        return None
    if os not in CLOSED_VALUES["os"]:
        raise DeviceError(f"os must be one of {sorted(CLOSED_VALUES['os'])}")
    return os


def _check_unique(existing: Sequence[DeviceView], name: str,
                  exclude: uuid.UUID | None = None) -> None:
    """Names are unique per principal among non-revoked devices, case-insensitively."""
    if any(d.name.lower() == name.lower() and d.id != exclude and not d.revoked
           for d in existing):
        raise DeviceError(f"a device named {name!r} already exists")


def _check_add(principal_id: str, name: str, kind: str, approved_by: str) -> str:
    if principal_id != OWNER_PRINCIPAL_ID:
        # Guests never own devices (IMP-4); multi-user is out of alpha.
        raise DeviceError("only the owner can have devices")
    if kind not in DEVICE_KINDS:
        raise DeviceError(f"kind must be one of {list(DEVICE_KINDS)}")
    if approved_by not in APPROVALS:
        raise DeviceError(f"approved_by must be one of {list(APPROVALS)}")
    try:
        return valid_device_name(name)
    except ValueError as exc:
        raise DeviceError(str(exc)) from exc


class _Base:
    def __init__(self, auth: AuthService | None, clock: Clock | None) -> None:
        self.auth = auth
        self.clock: Clock = clock or (auth.clock if auth is not None else system_clock)

    async def _revoke_connections(self, device_id: uuid.UUID,
                                  conns: Sequence[ConnSummary]) -> int:
        n = 0
        for c in conns:
            if c.device_id == device_id and not c.revoked and self.auth is not None:
                n += int(await self.auth.revoke_connection(c.id))
        return n

    async def connections(self) -> Sequence[ConnSummary]:  # pragma: no cover - overridden
        raise NotImplementedError


# ---------------------------------------------------------------- memory
class MemoryDeviceRegistry(_Base):
    """In-memory registry (unit tests, ``SELFMCP_USE_FAKES=1``). Connection rows live in the
    auth module's ``MemoryAuthStore``; identity columns are kept here."""

    def __init__(self, auth: AuthService | None = None, *, clock: Clock | None = None) -> None:
        super().__init__(auth, clock)
        self.devices: dict[uuid.UUID, DeviceView] = {}
        self.bindings: dict[uuid.UUID, ConnIdentity] = {}

    async def get(self, device_id: uuid.UUID) -> DeviceView | None:
        return self.devices.get(device_id)

    async def list(self, principal_id: str, *,
                   include_revoked: bool = False) -> Sequence[DeviceView]:
        return sorted((d for d in self.devices.values() if d.principal_id == principal_id
                       and (include_revoked or not d.revoked)),
                      key=lambda d: (d.created_at or self.clock.now(), d.name))

    async def add(self, *, principal_id: str, name: str, kind: DeviceKind,
                  os: str | None = None, approved_by: str) -> DeviceView:
        name = _check_add(principal_id, name, kind, approved_by)
        os = _check_os(os)
        _check_unique(await self.list(principal_id), name)
        d = DeviceView(id=uuid.uuid4(), principal_id=principal_id, name=name, kind=kind,
                       os=os, created_at=self.clock.now())
        self.devices[d.id] = d
        return d

    async def rename(self, device_id: uuid.UUID, name: str) -> DeviceView:
        d = self.devices.get(device_id)
        if d is None:
            raise DeviceError("unknown device")
        try:
            name = valid_device_name(name)
        except ValueError as exc:
            raise DeviceError(str(exc)) from exc
        _check_unique(await self.list(d.principal_id), name, exclude=device_id)
        d = replace(d, name=name)
        self.devices[device_id] = d
        return d

    async def revoke(self, device_id: uuid.UUID) -> int:
        d = self.devices.get(device_id)
        if d is None:
            raise DeviceError("unknown device")
        if not d.revoked:
            self.devices[device_id] = replace(d, revoked_at=self.clock.now())
        return await self._revoke_connections(device_id, await self.connections())

    async def report_facts(self, device_id: uuid.UUID,
                           facts: Mapping[str, Sequence[str] | str], *,
                           source: FactSource) -> FactReport:
        d = self.devices.get(device_id)
        if d is None or d.revoked:
            raise DeviceError("unknown or revoked device")
        rep = clean_facts(facts, source, self.clock.now())
        keys = {f.key for f in rep.accepted}
        kept = tuple(f for f in d.facts if f.key not in keys)
        self.devices[device_id] = replace(d, facts=kept + rep.accepted)
        return rep

    async def bind_connection(self, conn_id: uuid.UUID, ident: ConnIdentity) -> bool:
        self.bindings[conn_id] = ident
        store: Any = self.auth.store if self.auth is not None else None
        rows = getattr(store, "connections", None)
        if isinstance(rows, dict) and conn_id in rows:
            rows[conn_id].device_id = ident.device_id
            return True
        return self.auth is None

    async def connection_identity(self, conn_id: uuid.UUID) -> ConnIdentity | None:
        if conn_id in self.bindings:
            return self.bindings[conn_id]
        if self.auth is None:
            return None
        conn = await self.auth.store.get_connection(conn_id)
        return None if conn is None else ConnIdentity(device_id=conn.device_id)

    async def connections(self) -> Sequence[ConnSummary]:
        if self.auth is None:
            return []
        out = []
        for c in await self.auth.store.list_connections():
            b = self.bindings.get(c.id)
            out.append(ConnSummary(
                id=c.id, label=c.label, family=c.family, oauth_client_id=c.oauth_client_id,
                device_id=b.device_id if b else c.device_id, created_at=c.created_at,
                last_used_at=c.last_used_at, revoked=c.revoked_at is not None))
        return out


# ---------------------------------------------------------------- Postgres
SessionSource = Callable[[], async_sessionmaker[AsyncSession]]


class SqlDeviceRegistry(_Base):
    def __init__(self, sessions: SessionSource, auth: AuthService | None = None, *,
                 clock: Clock | None = None) -> None:
        super().__init__(auth, clock)
        self._sessions = sessions

    def _s(self) -> AsyncSession:
        return self._sessions()()

    @staticmethod
    def _view(d: Device, facts: Sequence[DeviceFactRow]) -> DeviceView:
        return DeviceView(
            id=d.id, principal_id=d.principal_id, name=d.name,
            kind=d.kind,  # type: ignore[arg-type]
            os=d.os, created_at=d.created_at, revoked_at=d.revoked_at,
            facts=tuple(DeviceFact(key=f.key, value=f.value,  # type: ignore[arg-type]
                                   source=f.source,  # type: ignore[arg-type]
                                   observed_at=f.observed_at)
                        for f in sorted(facts, key=lambda f: (f.key, f.value))))

    async def _views(self, s: AsyncSession, devices: Sequence[Device]) -> list[DeviceView]:
        if not devices:
            return []
        rows = (await s.execute(select(DeviceFactRow).where(
            DeviceFactRow.device_id.in_([d.id for d in devices])))).scalars().all()
        by: dict[uuid.UUID, list[DeviceFactRow]] = {}
        for r in rows:
            by.setdefault(r.device_id, []).append(r)
        return [self._view(d, by.get(d.id, [])) for d in devices]

    async def get(self, device_id: uuid.UUID) -> DeviceView | None:
        async with self._s() as s:
            d = await s.get(Device, device_id)
            return None if d is None else (await self._views(s, [d]))[0]

    async def list(self, principal_id: str, *,
                   include_revoked: bool = False) -> Sequence[DeviceView]:
        q = select(Device).where(Device.principal_id == principal_id)
        if not include_revoked:
            q = q.where(Device.revoked_at.is_(None))
        async with self._s() as s:
            rows = (await s.execute(q.order_by(Device.created_at, Device.name))).scalars().all()
            return await self._views(s, rows)

    async def add(self, *, principal_id: str, name: str, kind: DeviceKind,
                  os: str | None = None, approved_by: str) -> DeviceView:
        name = _check_add(principal_id, name, kind, approved_by)
        os = _check_os(os)
        d = Device(id=uuid.uuid4(), principal_id=principal_id, name=name, kind=kind, os=os,
                   approved_by=approved_by, created_at=self.clock.now())
        async with self._s() as s:
            async with s.begin():
                await self._lock_names(s, principal_id)
                await self._assert_free(s, principal_id, name, None)
                s.add(d)
            await s.refresh(d)
            return self._view(d, [])

    @staticmethod
    async def _lock_names(s: AsyncSession, principal_id: str) -> None:
        """Serialise name checks per principal so a clash gives a clear ``DeviceError``.
        The guarantee is the unique index ``ux_device_principal_name`` (migration 0004)."""
        if s.get_bind().dialect.name == "postgresql":
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                            {"k": f"selfmcp.device-name:{principal_id}"})

    @staticmethod
    async def _assert_free(s: AsyncSession, principal_id: str, name: str,
                           exclude: uuid.UUID | None) -> None:
        q = select(Device.id).where(Device.principal_id == principal_id,
                                    Device.revoked_at.is_(None),
                                    func.lower(Device.name) == name.lower())
        if exclude is not None:
            q = q.where(Device.id != exclude)
        if (await s.execute(q.limit(1))).first() is not None:
            raise DeviceError(f"a device named {name!r} already exists")

    async def rename(self, device_id: uuid.UUID, name: str) -> DeviceView:
        try:
            name = valid_device_name(name)
        except ValueError as exc:
            raise DeviceError(str(exc)) from exc
        async with self._s() as s, s.begin():
            d = await s.get(Device, device_id)
            if d is None:
                raise DeviceError("unknown device")
            await self._lock_names(s, d.principal_id)
            await self._assert_free(s, d.principal_id, name, device_id)
            await s.execute(update(Device).where(Device.id == device_id).values(name=name))
        got = await self.get(device_id)
        assert got is not None
        return got

    async def revoke(self, device_id: uuid.UUID) -> int:
        async with self._s() as s:
            d = await s.get(Device, device_id)
            if d is None:
                raise DeviceError("unknown device")
            if d.revoked_at is None:
                d.revoked_at = self.clock.now()
                await s.commit()
        return await self._revoke_connections(device_id, await self.connections())

    async def report_facts(self, device_id: uuid.UUID,
                           facts: Mapping[str, Sequence[str] | str], *,
                           source: FactSource) -> FactReport:
        rep = clean_facts(facts, source, self.clock.now())
        async with self._s() as s, s.begin():
            d = await s.get(Device, device_id, with_for_update=True)
            if d is None or d.revoked_at is not None:
                raise DeviceError("unknown or revoked device")
            keys = sorted({f.key for f in rep.accepted})
            if keys:
                await s.execute(delete(DeviceFactRow).where(
                    DeviceFactRow.device_id == device_id, DeviceFactRow.key.in_(keys)))
            for f in rep.accepted:
                s.add(DeviceFactRow(device_id=device_id, key=f.key, value=f.value,
                                    source=f.source, observed_at=f.observed_at))
        return rep

    async def bind_connection(self, conn_id: uuid.UUID, ident: ConnIdentity) -> bool:
        async with self._s() as s:
            n = (await s.execute(update(ClientConnection).where(ClientConnection.id == conn_id)
                                 .values(device_id=ident.device_id,
                                         principal_id=ident.principal_id,
                                         client_verified=ident.client_verified))
                 ).rowcount  # type: ignore[attr-defined]
            await s.commit()
            return bool(n)

    async def connection_identity(self, conn_id: uuid.UUID) -> ConnIdentity | None:
        q = (select(ClientConnection.principal_id, ClientConnection.client_verified,
                    ClientConnection.device_id).where(ClientConnection.id == conn_id))
        async with self._s() as s:
            row = (await s.execute(q)).first()
        if row is None:
            return None
        return ConnIdentity(principal_id=row[0] or OWNER_PRINCIPAL_ID,
                            client_verified=bool(row[1]), device_id=row[2])

    async def connections(self) -> Sequence[ConnSummary]:
        q = select(ClientConnection).order_by(ClientConnection.created_at)
        async with self._s() as s:
            rows = (await s.execute(q)).scalars().all()
        return [ConnSummary(id=c.id, label=c.label, family=c.family,
                            oauth_client_id=c.oauth_client_id, device_id=c.device_id,
                            created_at=c.created_at, last_used_at=c.last_used_at,
                            revoked=c.revoked_at is not None) for c in rows]


def registry_for(auth: AuthService, sessions: SessionSource | None = None,
                 ) -> MemoryDeviceRegistry | SqlDeviceRegistry:
    """The registry matching the auth store (SQL store → SQL registry)."""
    from selfmcp_server.auth.store_sql import SqlAuthStore

    if isinstance(auth.store, SqlAuthStore):
        return SqlDeviceRegistry(sessions or auth.store._sessions, auth)
    return MemoryDeviceRegistry(auth)


if TYPE_CHECKING:  # static conformance with the WS-C0 contract
    from selfmcp_core.contracts.devices import DeviceRegistry

    _m: DeviceRegistry = MemoryDeviceRegistry()
    _s: DeviceRegistry = SqlDeviceRegistry(lambda: async_sessionmaker())
    _mx: DeviceRegistryExt = MemoryDeviceRegistry()
    _sx: DeviceRegistryExt = SqlDeviceRegistry(lambda: async_sessionmaker())
