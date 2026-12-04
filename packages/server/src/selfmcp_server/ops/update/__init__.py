"""App side of updates (ARCH §14.1; ADR 0074, ADR 0076): the maintenance guard the MCP
front asks before every tool call, ``selfmcp ops ...`` for the updater, the update
history, and the panel's client of the updater API."""

from __future__ import annotations

from typing import TYPE_CHECKING

from selfmcp_server.ops.update.maintenance import MaintenanceGuard, StaticMaintenance

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["MaintenanceGuard", "StaticMaintenance", "register"]


def register(ctx: AppContext) -> None:
    from selfmcp_server.ops.update.cli import build_ops_cli

    if not ctx.settings.use_fakes and ctx.services.maintenance is None:
        ctx.provide("maintenance", MaintenanceGuard(lambda: ctx.sessions))
    ctx.add_cli(build_ops_cli(ctx), "ops")
