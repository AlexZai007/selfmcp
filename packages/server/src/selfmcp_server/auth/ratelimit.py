"""In-process rate limits and lockouts (ARCH §5.4, S11). Checked **before** hashing.

Single-process state: fine for the one-app-container deploy; a restart resets it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass

from selfmcp_core.clock import Clock


class SlidingWindow:
    """At most ``limit`` hits per ``window_s`` seconds per key."""

    def __init__(self, limit: int, window_s: float, clock: Clock, max_keys: int = 10000) -> None:
        self.limit, self.window_s, self.clock, self.max_keys = limit, window_s, clock, max_keys
        self._hits: dict[str, deque[float]] = {}

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def retry_after(self, key: str) -> float:
        """Seconds until a hit is allowed; 0 means allowed now (does not record)."""
        q = self._hits.get(key)
        if not q:
            return 0.0
        now = self._now()
        while q and q[0] <= now - self.window_s:
            q.popleft()
        if len(q) < self.limit:
            return 0.0
        return max(0.0, q[0] + self.window_s - now)

    def hit(self, key: str) -> bool:
        """Record a hit; False (not recorded) if over the limit."""
        if self.retry_after(key) > 0:
            return False
        if len(self._hits) >= self.max_keys and key not in self._hits:
            self._hits = {k: v for k, v in self._hits.items() if v}
            if len(self._hits) >= self.max_keys:
                self._hits.pop(next(iter(self._hits)))
        self._hits.setdefault(key, deque()).append(self._now())
        return True


@dataclass
class _Fail:
    count: int = 0
    until: float = 0.0


class Lockout:
    """Exponential lockout after ``after`` consecutive failures per key."""

    def __init__(self, after: int, base_s: float, max_s: float, clock: Clock) -> None:
        self.after, self.base_s, self.max_s, self.clock = after, base_s, max_s, clock
        self._state: dict[str, _Fail] = {}

    def retry_after(self, key: str) -> float:
        st = self._state.get(key)
        if st is None:
            return 0.0
        return max(0.0, st.until - self.clock.now().timestamp())

    def failure(self, key: str) -> None:
        st = self._state.setdefault(key, _Fail())
        st.count += 1
        if st.count >= self.after:
            delay = min(self.max_s, self.base_s * 2 ** (st.count - self.after))
            st.until = self.clock.now().timestamp() + delay

    def success(self, key: str) -> None:
        self._state.pop(key, None)


class Limits:
    """All auth limits of one process."""

    def __init__(self, *, dcr_per_hour: int, login_max: int, login_window_s: float,
                 lockout_after: int, lockout_base_s: float, lockout_max_s: float,
                 token_per_min: int, login_concurrency: int, clock: Clock) -> None:
        self.dcr = SlidingWindow(dcr_per_hour, 3600, clock)
        self.login = SlidingWindow(login_max, login_window_s, clock)
        self.lockout = Lockout(lockout_after, lockout_base_s, lockout_max_s, clock)
        self.token = SlidingWindow(token_per_min, 60, clock)
        self.login_slots = asyncio.Semaphore(login_concurrency)
