"""Which connection keeps the vault awake (ADR 0051 #4).

The relock timer counts owner tool calls (ARCH §6.3). Home shows, per connection, when
it last counted, so the owner can see who keeps secrets unlocked and revoke it. Memory of
this web process only: it starts empty after a restart, which only hides history, never
extends the timer (vaultd holds the timer itself).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

MAX_CONNECTIONS = 32


@dataclass(frozen=True)
class AwakeBy:
    connection_id: UUID
    label: str  # display only (IMP-2): the client's own label, shown as data
    at: datetime


class KeepAwake:
    def __init__(self, limit: int = MAX_CONNECTIONS) -> None:
        self._last: dict[UUID, AwakeBy] = {}
        self._limit = limit

    def note(self, connection_id: UUID, label: str, at: datetime) -> None:
        self._last.pop(connection_id, None)
        self._last[connection_id] = AwakeBy(connection_id, label[:80], at)
        while len(self._last) > self._limit:  # drop the oldest
            self._last.pop(next(iter(self._last)))

    def recent(self, limit: int = 5) -> list[AwakeBy]:
        return sorted(self._last.values(), key=lambda a: a.at, reverse=True)[:limit]
