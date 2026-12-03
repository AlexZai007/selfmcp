"""WS3 tiering: ``TieringEngine`` (per-principal tool view, auto-pins) + ``selfmcp pins``."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Annotated, Any

import typer

from selfmcp_server.tiering.settings import TieringSettings

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.tiering.view import Tiering

log = logging.getLogger(__name__)

__all__ = ["TieringSettings", "register"]  # engine: selfmcp_server.tiering.view.Tiering


def _cli(ctx: AppContext, engine: Tiering) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Pinned tools (ARCH §3.5).")

    def run(coro: Any) -> Any:
        async def main() -> Any:
            try:
                return await coro
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()

        return asyncio.run(main())

    @app.command("recompute")
    def recompute() -> None:
        """Recompute auto-pins now (publishes at most once per 24 h)."""
        change = run(engine.recompute_now())
        typer.echo(f"pinned={change.pinned} unpinned={change.unpinned} "
                   f"published={change.published} version={change.version}")

    @app.command("pin")
    def pin(name: Annotated[str, typer.Argument(help="Exposed tool name")]) -> None:
        """Pin a tool manually (always listed)."""
        typer.echo(f"version {run(engine.catalog.set_manual_pin(name, True))}")

    @app.command("unpin")
    def unpin(name: Annotated[str, typer.Argument(help="Exposed tool name")]) -> None:
        """Remove a manual pin."""
        typer.echo(f"version {run(engine.catalog.set_manual_pin(name, False))}")

    @app.command("list")
    def list_pins() -> None:
        """Show pinned tools and scores."""
        async def show() -> list[str]:
            snap = await engine.catalog.snapshot()
            return [f"{e.exposed_name}\t{'manual' if e.pinned_manual else 'auto'}\t"
                    f"{snap.scores.get(e.exposed_name, 0.0):.3f}"
                    for e in snap.active() if e.pinned_manual or e.pinned_auto]

        for line in run(show()):
            typer.echo(line)

    return app


def register(ctx: AppContext) -> None:
    # Imported here: catalog.core imports tiering.names (no import cycle at package load).
    from selfmcp_server.catalog.core import CatalogBase
    from selfmcp_server.tiering.view import Tiering

    catalog = ctx.services.catalog
    if not isinstance(catalog, CatalogBase):
        log.warning("tiering needs the WS3 catalog store; slot left to other providers")
        return
    settings = TieringSettings()
    engine = Tiering(catalog, settings=settings, calllog=lambda: ctx.services.calllog,
                     profile=lambda: ctx.services.profile,
                     secrets=lambda: ctx.services.secrets, canary=ctx.settings.canary,
                     clock=ctx.clock,
                     # cold_start_pin hints from the connector registry once it fills a
                     # ``connectors`` slot (WS-C3); absent -> built-in cold start only.
                     hints=lambda: getattr(ctx.services, "connectors", None),
                     devices=lambda: getattr(ctx.services, "devices", None))
    ctx.provide("tiering", engine)
    ctx.add_cli(_cli(ctx, engine), "pins")
    if settings.schedule and not ctx.settings.use_fakes and ctx.settings.env != "test":

        @ctx.jobs.periodic(cron=settings.cron, periodic_id="tiering.recompute_pins")
        @ctx.jobs.task(name="tiering.recompute_pins", queue="maintenance")
        async def recompute_pins(timestamp: int) -> None:
            change = await engine.recompute_now()
            log.info("nightly pins", extra={"fields": {"published": change.published}})
