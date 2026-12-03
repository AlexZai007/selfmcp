"""Token used from a network not seen before -> owner alert (ARCH §5.6 IMP-9, ADR 0045).

Every verified bearer request reports ``(connection, client address)``. The address is
reduced to a prefix (/24 for IPv4, /48 for IPv6; never stored in full). The first network
of a connection is its baseline; any later new prefix is recorded with ``alerted_at`` and
raised once: an Inbox notice (topic ``auth.new_network``) when an Inbox is wired, and the
``notify`` hook. The table itself is the durable alert list (``alerts()``), so nothing is
lost without an Inbox. There is no GeoIP database: the alert compares prefixes (ADR 0040).
"""

from __future__ import annotations

import dataclasses
import ipaddress
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.inbox import Inbox, InboxItem
from selfmcp_core.db.models.panel import ConnectionNetwork

log = logging.getLogger(__name__)
Sighting = Literal["baseline", "known", "new"]
TOUCH_EVERY = timedelta(minutes=10)
MAX_NETWORKS_PER_CONNECTION = 200  # rows kept per connection; alerts continue past it
CAP_ALERT_EVERY = timedelta(hours=1)


def network_of(ip: str | None) -> str | None:
    """``203.0.113.7`` -> ``203.0.113.0/24``; IPv6 -> /48. None for anything that is not
    an address (``testclient``, ``unknown``) and for loopback."""
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_unspecified:
        return None
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def rate_key(ip: str | None) -> str | None:
    """Rate-limit key of a client: the IPv4 address, or the /64 of an IPv6 address (one
    host owns a whole /64, so the full address would be a free new key per request).
    Unparseable values (``testclient``) are their own key."""
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ip.strip()[:64]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.version == 4:
        return str(addr)
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


@dataclass(frozen=True)
class NetworkAlert:
    connection_id: uuid.UUID
    network: str
    first_seen_at: datetime
    alerted_at: datetime | None = None
    acknowledged_at: datetime | None = None


class NetworkStore(Protocol):
    async def sight(self, connection_id: uuid.UUID, network: str,
                    now: datetime) -> Sighting: ...  # atomic per (connection, network)
    async def alerts(self, *, pending_only: bool = True) -> Sequence[NetworkAlert]: ...
    async def acknowledge(self, connection_id: uuid.UUID, network: str,
                          now: datetime) -> bool: ...
    async def count(self, connection_id: uuid.UUID) -> int: ...
    async def known(self, connection_id: uuid.UUID, network: str) -> bool: ...


class MemoryNetworkStore:
    def __init__(self) -> None:
        self.rows: dict[tuple[uuid.UUID, str], NetworkAlert] = {}

    async def sight(self, connection_id: uuid.UUID, network: str, now: datetime) -> Sighting:
        if (connection_id, network) in self.rows:
            return "known"
        first = not any(c == connection_id for c, _ in self.rows)
        self.rows[(connection_id, network)] = NetworkAlert(
            connection_id, network, now, alerted_at=None if first else now)
        return "baseline" if first else "new"

    async def alerts(self, *, pending_only: bool = True) -> Sequence[NetworkAlert]:
        return [a for a in self.rows.values() if a.alerted_at is not None
                and not (pending_only and a.acknowledged_at is not None)]

    async def acknowledge(self, connection_id: uuid.UUID, network: str,
                          now: datetime) -> bool:
        a = self.rows.get((connection_id, network))
        if a is None or a.alerted_at is None or a.acknowledged_at is not None:
            return False
        self.rows[(connection_id, network)] = dataclasses.replace(a, acknowledged_at=now)
        return True

    async def count(self, connection_id: uuid.UUID) -> int:
        return sum(1 for c, _ in self.rows if c == connection_id)

    async def known(self, connection_id: uuid.UUID, network: str) -> bool:
        return (connection_id, network) in self.rows


class SqlNetworkStore:
    """``connection_network`` (migration 0005)."""

    def __init__(self, sessions: Callable[[], async_sessionmaker[AsyncSession]]) -> None:
        self._sessions = sessions

    def _s(self) -> AsyncSession:
        return self._sessions()()

    async def sight(self, connection_id: uuid.UUID, network: str, now: datetime) -> Sighting:
        # One statement per sighting; the advisory lock makes "is this the first network of
        # the connection" and the insert one step for concurrent requests.
        async with self._s() as s:
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                            {"k": f"connnet:{connection_id}"})
            touched = (await s.execute(
                update(ConnectionNetwork)
                .where(ConnectionNetwork.connection_id == connection_id,
                       ConnectionNetwork.network == network)
                .values(last_seen_at=now).returning(ConnectionNetwork.network))).first()
            if touched is not None:
                await s.commit()
                return "known"
            first = (await s.execute(select(ConnectionNetwork.network).where(
                ConnectionNetwork.connection_id == connection_id).limit(1))).first() is None
            s.add(ConnectionNetwork(connection_id=connection_id, network=network,
                                    first_seen_at=now, last_seen_at=now,
                                    alerted_at=None if first else now))
            await s.commit()
            return "baseline" if first else "new"

    async def alerts(self, *, pending_only: bool = True) -> Sequence[NetworkAlert]:
        stmt = select(ConnectionNetwork).where(ConnectionNetwork.alerted_at.is_not(None)) \
            .order_by(ConnectionNetwork.alerted_at.desc()).limit(200)
        if pending_only:
            stmt = stmt.where(ConnectionNetwork.acknowledged_at.is_(None))
        async with self._s() as s:
            return [NetworkAlert(r.connection_id, r.network, r.first_seen_at, r.alerted_at,
                                 r.acknowledged_at) for r in (await s.execute(stmt)).scalars()]

    async def acknowledge(self, connection_id: uuid.UUID, network: str,
                          now: datetime) -> bool:
        stmt = (update(ConnectionNetwork)
                .where(ConnectionNetwork.connection_id == connection_id,
                       ConnectionNetwork.network == network,
                       ConnectionNetwork.alerted_at.is_not(None),
                       ConnectionNetwork.acknowledged_at.is_(None))
                .values(acknowledged_at=now).returning(ConnectionNetwork.network))
        async with self._s() as s:
            row = (await s.execute(stmt)).first()
            await s.commit()
            return row is not None

    async def known(self, connection_id: uuid.UUID, network: str) -> bool:
        async with self._s() as s:
            return (await s.execute(select(ConnectionNetwork.network).where(
                ConnectionNetwork.connection_id == connection_id,
                ConnectionNetwork.network == network))).first() is not None

    async def count(self, connection_id: uuid.UUID) -> int:
        from sqlalchemy import func

        async with self._s() as s:
            return int((await s.execute(select(func.count()).select_from(ConnectionNetwork)
                                        .where(ConnectionNetwork.connection_id
                                               == connection_id))).scalar_one())


Notify = Callable[[NetworkAlert, str], Awaitable[None]]  # (alert, connection label)


class NetworkWatch:
    def __init__(self, store: NetworkStore, *, clock: Clock = system_clock,
                 inbox: Callable[[], Inbox | None] | None = None,
                 notify: Notify | None = None) -> None:
        self.store, self.clock = store, clock
        self._inbox = inbox or (lambda: None)
        self.notify = notify
        self._seen: dict[tuple[uuid.UUID, str], datetime] = {}
        self._cap_alerted: dict[uuid.UUID, datetime] = {}

    async def observe(self, connection_id: uuid.UUID, ip: str | None, *,
                      label: str = "") -> NetworkAlert | None:
        """Record one use of a connection's token; returns the alert when this is a new
        network for a connection that already had one."""
        network = network_of(ip)
        if network is None:
            return None
        now = self.clock.now()
        key = (connection_id, network)
        last = self._seen.get(key)
        if last is not None and now - last < TOUCH_EVERY:
            return None
        if last is None and await self.store.count(connection_id) >= \
                MAX_NETWORKS_PER_CONNECTION:
            # The table stops growing here, the alerts do not: a network past the cap is
            # by definition one we never recorded. Raised at most once per CAP_ALERT_EVERY
            # per connection, without a row (nothing is remembered about it).
            if await self.store.known(connection_id, network):
                self._seen[key] = now
                return None
            return await self._over_cap(connection_id, network, now, label)
        sighting = await self.store.sight(connection_id, network, now)
        if len(self._seen) > 20000:
            self._seen.clear()
        self._seen[key] = now
        if sighting != "new":
            return None
        return await self._raise(connection_id, network, now, label,
                                 dedupe=f"net:{connection_id}:{network}")

    async def _over_cap(self, connection_id: uuid.UUID, network: str, now: datetime,
                        label: str) -> NetworkAlert | None:
        last = self._cap_alerted.get(connection_id)
        if last is not None and now - last < CAP_ALERT_EVERY:
            return None
        if len(self._cap_alerted) > 20000:
            self._cap_alerted.clear()
        self._cap_alerted[connection_id] = now
        window = int(now.timestamp() // CAP_ALERT_EVERY.total_seconds())
        return await self._raise(connection_id, network, now, label, over_cap=True,
                                 dedupe=f"net:{connection_id}:cap:{window}")

    async def _raise(self, connection_id: uuid.UUID, network: str, now: datetime,
                     label: str, *, dedupe: str, over_cap: bool = False) -> NetworkAlert:
        alert = NetworkAlert(connection_id, network, now, alerted_at=now)
        log.warning("token used from a new network",
                    extra={"fields": {"connection": str(connection_id), "network": network,
                                      "over_cap": over_cap}})
        inbox = self._inbox()
        if inbox is not None:
            await inbox.add(InboxItem(
                id=ids.inbox_notice_id(), kind="notice", topic="auth.new_network",
                status="pending", created_at=now, connection_id=connection_id,
                body={"network": network, "connection": label[:80],
                      **({"too_many_networks": True} if over_cap else {})},
                dedupe_key=dedupe))
        if self.notify is not None:
            try:
                await self.notify(alert, label)
            except Exception:  # the alert is recorded; a sink that fails must not undo it
                log.warning("new-network notification failed", exc_info=True)
        return alert

    async def alerts(self, *, pending_only: bool = True) -> Sequence[NetworkAlert]:
        return await self.store.alerts(pending_only=pending_only)

    async def acknowledge(self, connection_id: uuid.UUID, network: str) -> bool:
        """Owner: "that was me". The network stays known; the alert leaves the list."""
        return await self.store.acknowledge(connection_id, network, self.clock.now())


class NetworkAwareVerifier:
    """Wraps the ``token_verifier`` slot: every accepted bearer token is reported to the
    watch. A failing watch never fails a request."""

    def __init__(self, inner: Any, watch: NetworkWatch, client_ip: Callable[[], str | None],
                 principal_claim: str = "principal") -> None:
        self.inner, self.watch = inner, watch
        self._ip, self._claim = client_ip, principal_claim

    def __getattr__(self, name: str) -> Any:  # ``service``, ``registry``, ``resolve`` ...
        return getattr(self.inner, name)

    def for_git(self) -> NetworkAwareVerifier:
        """The notes git remote's verifier (accepts ``{git}`` tokens), still watched."""
        inner_git = getattr(self.inner, "for_git", None)
        if inner_git is None:
            return self
        return NetworkAwareVerifier(inner_git(), self.watch, self._ip, self._claim)

    async def verify_token(self, token: str) -> Any:
        at = await self.inner.verify_token(token)
        if at is None:
            return None
        p = (getattr(at, "claims", None) or {}).get(self._claim)
        conn = getattr(p, "connection_id", None)
        if isinstance(conn, uuid.UUID):
            try:
                await self.watch.observe(conn, self._ip(),
                                         label=str(getattr(p, "client_label", "")))
            except Exception:
                log.warning("network watch failed", exc_info=True)
        return at

    async def principal(self, token: str) -> Any:
        return await self.inner.principal(token)
