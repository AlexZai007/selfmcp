"""Maintenance mode as the app sees it (ARCH §14.1 O17; ADR 0074 #3, ADR 0076).

The updater writes the ``settings`` row ``maintenance`` (through ``psql`` in the postgres
container, so it works when the app is broken); the MCP front asks ``tool_error()`` before
every tool call and answers with the retryable ``maintenance_tool_error``. Tool lists,
discovery and sign-in keep working, so clients stay connected and logged in.

The row is read at most every ``ttl`` seconds; a database error counts as "not in
maintenance" (the call then fails or succeeds on its own merits).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.contracts.updater import (
    MAINTENANCE_SETTING_KEY,
    Maintenance,
    maintenance_tool_error,
)
from selfmcp_core.db.models.settings import SettingRow

log = logging.getLogger(__name__)

DEFAULT_TTL_S = 2.0


class MaintenanceGuard:
    def __init__(self, sessions: Callable[[], async_sessionmaker[AsyncSession]], *,
                 ttl_s: float = DEFAULT_TTL_S,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._sessions = sessions
        self.ttl_s = ttl_s
        self._mono = monotonic
        self._cached: tuple[float, Maintenance] | None = None

    async def current(self) -> Maintenance:
        now = self._mono()
        if self._cached is not None and now - self._cached[0] < self.ttl_s:
            return self._cached[1]
        try:
            async with self._sessions()() as s:
                value = (await s.execute(select(SettingRow.value_json).where(
                    SettingRow.key == MAINTENANCE_SETTING_KEY))).scalar_one_or_none()
            m = Maintenance.from_json(value if isinstance(value, dict) else None)
        except Exception:
            log.warning("maintenance flag unreadable", exc_info=True)
            m = Maintenance(on=False)
        self._cached = (now, m)
        return m

    async def tool_error(self) -> dict[str, Any] | None:
        m = await self.current()
        return maintenance_tool_error(m) if m.on else None

    async def set(self, m: Maintenance) -> None:
        """The CLI's ``selfmcp ops maintenance on|off`` (the updater uses psql)."""
        value = m.to_json()
        async with self._sessions()() as s, s.begin():
            stmt = insert(SettingRow).values(key=MAINTENANCE_SETTING_KEY, value_json=value,
                                             updated_at=datetime.now(UTC))
            await s.execute(stmt.on_conflict_do_update(
                index_elements=[SettingRow.key],
                set_={"value_json": value, "updated_at": datetime.now(UTC)}))
        self._cached = None


class StaticMaintenance:
    """Tests and fakes: a fixed flag."""

    def __init__(self, m: Maintenance | None = None) -> None:
        self.m = m or Maintenance(on=False)

    async def current(self) -> Maintenance:
        return self.m

    async def tool_error(self) -> dict[str, Any] | None:
        return maintenance_tool_error(self.m) if self.m.on else None

    async def set(self, m: Maintenance) -> None:
        self.m = m


def dumps(m: Maintenance) -> str:
    return json.dumps(m.to_json(), sort_keys=True)
