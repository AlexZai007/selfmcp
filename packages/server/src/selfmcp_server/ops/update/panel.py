"""What the panel's Updates screen reads and does (ADR 0076): the updater's live state
through its API, the finished runs from ``update_run``, and the owner's buttons (hold,
check now, update now)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from selfmcp_server.ops.update.client import UpdaterClient, UpdaterUnavailable, from_settings

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext


@dataclass
class UpdatesSource:
    client: UpdaterClient | None
    history_fn: Callable[[], Awaitable[Sequence[Any]]] | None = None

    @property
    def configured(self) -> bool:
        return self.client is not None

    async def state(self) -> dict[str, Any] | None:
        if self.client is None:
            raise UpdaterUnavailable("no updater is configured")
        return await self.client.state()

    async def history(self) -> Sequence[Any]:
        if self.history_fn is None:
            return []
        try:
            return await self.history_fn()
        except Exception:
            return []

    async def hold(self, held: bool) -> bool:
        return self.client is not None and await self.client.hold(held)

    async def check(self) -> bool:
        return self.client is not None and await self.client.check()

    async def apply_now(self) -> bool:
        return self.client is not None and await self.client.apply_now()


def source_for(ctx: AppContext) -> UpdatesSource:
    history_fn = None
    if not ctx.settings.use_fakes:
        from selfmcp_server.ops.update.history import recent

        async def history_fn() -> Sequence[Any]:
            return await recent(ctx.sessions)
    return UpdatesSource(client=from_settings(), history_fn=history_fn)
