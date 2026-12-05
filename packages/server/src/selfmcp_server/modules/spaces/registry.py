"""In-process ``LinkRegistry`` (one worker, ARCH §5.7; G22): open guest streams and running
guest tasks per link, so a revoke closes and cancels them at once."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import uuid
import weakref
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class KeyedLocks:
    """One ``asyncio.Lock`` per key, dropped when nobody holds or waits for it. Makes a
    count-then-insert budget atomic within the one worker (ARCH §5.7)."""

    def __init__(self) -> None:
        self._locks: weakref.WeakValueDictionary[Any, asyncio.Lock] = (
            weakref.WeakValueDictionary())

    def lock(self, key: Any) -> asyncio.Lock:
        lk = self._locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[key] = lk
        return lk


class LinkRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closers: dict[uuid.UUID, list[Callable[[], None]]] = {}

    def register(self, link_id: uuid.UUID, closer: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._closers.setdefault(link_id, []).append(closer)

        def unregister() -> None:
            with self._lock:
                lst = self._closers.get(link_id)
                if lst is not None and closer in lst:
                    lst.remove(closer)
                    if not lst:
                        del self._closers[link_id]
        return unregister

    def track_task(self, link_id: uuid.UUID, task: asyncio.Task[Any]) -> None:
        """Cancel ``task`` on revoke; unregisters itself when the task ends."""
        def cancel() -> None:
            task.cancel()

        unregister = self.register(link_id, cancel)
        task.add_done_callback(lambda _t: unregister())

    def revoke(self, link_id: uuid.UUID) -> int:
        with self._lock:
            closers = self._closers.pop(link_id, [])
        for c in closers:
            with contextlib.suppress(Exception):
                c()
        if closers:
            log.info("guest streams closed", extra={"fields": {"link_id": str(link_id),
                                                               "count": len(closers)}})
        return len(closers)

    def open_count(self, link_id: uuid.UUID) -> int:
        with self._lock:
            return len(self._closers.get(link_id, []))
