"""Backups, app side (ARCH §14.2; ADR 0074 #4, ADR 0078): the runner's plan, the run
history, the server keys wrapped under VK, and the app-side restore steps. The runner
itself (restic, pg_dump) is ``selfmcp_updater.backup``."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext


def register(ctx: AppContext) -> None:
    from selfmcp_server.ops.backup.cli import build_cli
    from selfmcp_server.ops.backup.keys import KeyWrapKeeper

    ctx.add_cli(build_cli(ctx), "backup")
    if ctx.services.vault is None or ctx.settings.use_fakes:
        return
    keeper = KeyWrapKeeper(ctx.services.vault, ctx.settings.secrets_dir)

    async def start() -> None:
        if ctx.process == "app":  # one writer per install
            await keeper.start()

    ctx.on_startup(start)
    ctx.on_shutdown(keeper.stop)
