"""Change events (PLAN M1 Interfaces). Postgres LISTEN/NOTIFY in prod, in-memory in fakes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from selfmcp_core.contracts.types import EventTopic


class EventBus(Protocol):
    async def publish(self, topic: EventTopic, version: int) -> None: ...
    def subscribe(self, topic: str) -> AsyncIterator[int]: ...
