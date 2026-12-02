"""EventBus implementations: in-process fan-out and Postgres LISTEN/NOTIFY (ARCH §3.7)."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any

from selfmcp_core.contracts.types import EventTopic

TOPICS: tuple[EventTopic, ...] = ("catalog_changed", "prompts_changed")
CHANNEL_PREFIX = "selfmcp_"


class Subscription(AsyncIterator[int]):
    """Registered at creation, so no event published after ``subscribe()`` is missed."""

    def __init__(self, bus: LocalEventBus, topic: str, maxsize: int) -> None:
        self._bus = bus
        self._topic = topic
        self.queue: asyncio.Queue[int] = asyncio.Queue(maxsize=maxsize)
        bus._subs[topic].add(self)

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> int:
        return await self.queue.get()

    async def aclose(self) -> None:
        self._bus._subs[self._topic].discard(self)

    def _push(self, version: int) -> None:
        try:
            self.queue.put_nowait(version)
        except asyncio.QueueFull:  # slow consumer: keep only the newest version
            _ = self.queue.get_nowait()
            self.queue.put_nowait(version)


class LocalEventBus:
    """In-process bus. Correct for a single process; use ``PgEventBus`` across workers."""

    def __init__(self, maxsize: int = 64) -> None:
        self._subs: dict[str, set[Subscription]] = defaultdict(set)
        self._maxsize = maxsize
        self.published: list[tuple[str, int]] = []

    async def publish(self, topic: EventTopic, version: int) -> None:
        self.published.append((topic, version))
        self._fanout(topic, version)

    def _fanout(self, topic: str, version: int) -> None:
        for sub in list(self._subs.get(topic, ())):
            sub._push(version)

    def subscribe(self, topic: str) -> Subscription:
        return Subscription(self, topic, self._maxsize)


class PgEventBus(LocalEventBus):
    """Postgres NOTIFY between processes; local subscribers are fed from LISTEN."""

    def __init__(self, conninfo: str, maxsize: int = 64) -> None:
        super().__init__(maxsize)
        self._conninfo = conninfo
        self._conn: Any = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        import asyncpg

        self._conn = await asyncpg.connect(self._conninfo)
        for topic in TOPICS:
            await self._conn.add_listener(CHANNEL_PREFIX + topic, self._on_notify)

    async def stop(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _on_notify(self, _conn: Any, _pid: int, channel: str, payload: str) -> None:
        topic = channel.removeprefix(CHANNEL_PREFIX)
        try:
            version = int(payload)
        except ValueError:
            return
        self._fanout(topic, version)

    async def publish(self, topic: EventTopic, version: int) -> None:
        if self._conn is None:
            raise RuntimeError("PgEventBus.start() was not called")
        self.published.append((topic, version))
        async with self._lock:
            await self._conn.execute("SELECT pg_notify($1, $2)", CHANNEL_PREFIX + topic,
                                     str(version))
