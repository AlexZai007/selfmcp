"""Bounded, cursor-addressed queues and a token bucket (bridge-side convenience checks).

The app re-validates everything (ARCH §4.8, ADR 0020 #10); these only keep the bridge's
own memory bounded and give well-behaved connectors early errors. Thread-safe.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # no runtime typing/dataclasses imports: RSS budget (ADR 0020 #34)
    from collections.abc import Callable
    from typing import Any


class TokenBucket:
    def __init__(self, rate_per_s: float, burst: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.clock = clock
        self.last = clock()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


class Item:
    __slots__ = ("payload", "seq", "size")

    def __init__(self, seq: int, payload: dict[str, Any], size: int = 0) -> None:
        self.seq = seq
        self.payload = payload
        self.size = size


class CursorQueue:
    """Append-only queue capped by count and by bytes (oldest dropped, counted in
    ``dropped``) with long-poll reads. ``size`` is the caller's estimate of an item's bytes
    (its JSON length); the byte cap keeps the bridge's RSS bounded when nobody polls."""

    def __init__(self, maxlen: int, max_bytes: int | None = None) -> None:
        self.items: deque[Item] = deque()
        self.maxlen = maxlen
        self.max_bytes = max_bytes
        self.bytes = 0
        self.seq = 0
        self.dropped = 0
        self._cond = threading.Condition()

    def put(self, payload: dict[str, Any], size: int = 0) -> int:
        with self._cond:
            self.seq += 1
            self.items.append(Item(self.seq, payload, size))
            self.bytes += size
            while self.items and (len(self.items) > self.maxlen or (
                    self.max_bytes is not None and self.bytes > self.max_bytes
                    and len(self.items) > 1)):
                self.bytes -= self.items.popleft().size
                self.dropped += 1
            self._cond.notify_all()
            return self.seq

    def after(self, cursor: int, limit: int) -> list[Item]:
        with self._cond:
            return [i for i in self.items if i.seq > cursor][:limit]

    def wait_after(self, cursor: int, limit: int, wait_s: float) -> list[Item]:
        with self._cond:
            if wait_s > 0:
                self._cond.wait_for(lambda: self.seq > cursor, timeout=wait_s)
        return self.after(cursor, limit)


class MessageQueue:
    """Bounded FIFO of child-initiated messages for the SSE stream (oldest dropped)."""

    def __init__(self, maxlen: int) -> None:
        self.items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self.dropped = 0
        self._cond = threading.Condition()

    def put(self, msg: dict[str, Any]) -> None:
        with self._cond:
            if len(self.items) == self.items.maxlen:
                self.dropped += 1
            self.items.append(msg)
            self._cond.notify_all()

    def get(self, timeout: float) -> dict[str, Any] | None:
        with self._cond:
            if not self._cond.wait_for(lambda: bool(self.items), timeout=timeout):
                return None
            return self.items.popleft()
