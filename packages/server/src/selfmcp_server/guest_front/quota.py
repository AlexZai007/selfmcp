"""Per-link quotas, the unknown-token limiter and the in-process link registry.

All three are in memory on purpose: alpha runs one worker (ARCH §5.7). Counters restart
with the process, which only ever gives a guest a fresh day early; the registry holds open
streams, which do not survive a restart anyway.
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from selfmcp_core.contracts.spaces import UNKNOWN_TOKEN_PER_IP_PER_MIN, LinkQuota

DAY = 86400.0
HOUR = 3600.0
MAX_SPAN = DAY  # no window is longer: a sweep may drop anything older
SWEEP_EVERY = 1000  # operations between sweeps of idle windows


@dataclass
class _Window:
    events: deque[tuple[float, int]] = field(default_factory=deque)

    def total(self, now: float, span: float) -> int:
        while self.events and self.events[0][0] <= now - span:
            self.events.popleft()
        return sum(n for _, n in self.events)

    def oldest(self) -> float | None:
        return self.events[0][0] if self.events else None


class QuotaExceeded(Exception):
    def __init__(self, what: str, reset_at: datetime) -> None:
        super().__init__(what)
        self.what, self.reset_at = what, reset_at

    def message(self) -> str:
        return (f"Quota exceeded for this share link ({self.what}). It resets at "
                f"{self.reset_at.isoformat(timespec='minutes')}.")


class QuotaBook:
    """Rolling windows per (link, counter): ``calls`` and ``bytes`` per day, thread
    ``posts`` per hour, ``drafts`` and ``delegated`` sends per day (ADR 0088 #10, #16)."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._w: dict[tuple[uuid.UUID, str], _Window] = {}
        self.pending: dict[uuid.UUID, list[str]] = {}  # guest draft ids per link
        self._ops = 0

    def _win(self, link_id: uuid.UUID, what: str) -> _Window:
        self._ops += 1
        if self._ops >= SWEEP_EVERY:
            self.sweep()
        return self._w.setdefault((link_id, what), _Window())

    def sweep(self) -> int:
        """Drop windows with no event inside ``MAX_SPAN`` and empty pending lists, so
        the book stays bounded by the links used in the last day."""
        self._ops = 0
        now = self.clock()
        dead = [k for k, w in self._w.items() if w.total(now, MAX_SPAN) == 0]
        for k in dead:
            del self._w[k]
        for lid in [lid for lid, ids in self.pending.items() if not ids]:
            del self.pending[lid]
        return len(dead)

    def check(self, link_id: uuid.UUID, what: str, limit: int, span: float,
              amount: int = 1) -> None:
        if span > MAX_SPAN:
            raise ValueError("quota windows are at most one day")
        now = self.clock()
        w = self._win(link_id, what)
        if w.total(now, span) + amount > limit:
            oldest = w.oldest() or now
            raise QuotaExceeded(what, datetime.fromtimestamp(oldest + span, UTC))

    def add(self, link_id: uuid.UUID, what: str, amount: int = 1) -> None:
        if amount > 0:
            self._win(link_id, what).events.append((self.clock(), amount))

    def take(self, link_id: uuid.UUID, what: str, limit: int, span: float,
             amount: int = 1) -> None:
        self.check(link_id, what, limit, span, amount)
        self.add(link_id, what, amount)

    def call(self, link_id: uuid.UUID, quota: LinkQuota) -> None:
        self.take(link_id, "calls", quota.calls_per_day, DAY)

    def forget(self, link_id: uuid.UUID) -> None:
        for key in [k for k in self._w if k[0] == link_id]:
            del self._w[key]
        self.pending.pop(link_id, None)


class UnknownTokenLimiter:
    """G3: at most ``UNKNOWN_TOKEN_PER_IP_PER_MIN`` unknown/expired/revoked tokens per IP
    and minute; checked before any database lookup."""

    def __init__(self, limit: int = UNKNOWN_TOKEN_PER_IP_PER_MIN, span: float = 60.0,
                 clock: Callable[[], float] = time.monotonic, max_ips: int = 50_000) -> None:
        self.limit, self.span, self.clock, self.max_ips = limit, span, clock, max_ips
        self._misses: dict[str, deque[float]] = {}

    def _q(self, ip: str) -> deque[float]:
        q = self._misses.get(ip)
        if q is None:
            if len(self._misses) >= self.max_ips:
                self._misses.clear()  # crude bound; a flood resets everyone, never blocks
            q = self._misses[ip] = deque()
        now = self.clock()
        while q and q[0] <= now - self.span:
            q.popleft()
        return q

    def blocked(self, ip: str) -> float | None:
        """Seconds until this IP may try again, or None."""
        q = self._q(ip)
        if len(q) >= self.limit:
            return max(1.0, q[0] + self.span - self.clock())
        return None

    def miss(self, ip: str) -> None:
        self._q(ip).append(self.clock())


class InProcessLinkRegistry:
    """``contracts.spaces.LinkRegistry``: open guest requests/streams per link. ``revoke``
    calls every closer (cancels the request's scope), so a revoked link loses its open
    streams at once (G22)."""

    def __init__(self) -> None:
        self._closers: dict[uuid.UUID, list[Callable[[], None]]] = {}

    def register(self, link_id: uuid.UUID, closer: Callable[[], None]) -> Callable[[], None]:
        self._closers.setdefault(link_id, []).append(closer)

        def unregister() -> None:
            lst = self._closers.get(link_id)
            if lst and closer in lst:
                lst.remove(closer)
                if not lst:
                    self._closers.pop(link_id, None)
        return unregister

    def revoke(self, link_id: uuid.UUID) -> int:
        closers = self._closers.pop(link_id, [])
        for c in closers:
            c()
        return len(closers)

    def open_count(self, link_id: uuid.UUID) -> int:
        return len(self._closers.get(link_id, []))


def reset_hint(after: timedelta) -> str:
    return (datetime.now(UTC) + after).isoformat(timespec="minutes")
