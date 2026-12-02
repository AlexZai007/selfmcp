"""``selfmcp notes ...`` admin commands."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import typer

from selfmcp_server.modules.notes.service import NotesService


def build_cli(make_service: Callable[[], NotesService]) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Notes repository and search index.")

    @app.command("init")
    def init() -> None:
        """Create the notes git repo and default permissions file if missing."""
        service = make_service()
        asyncio.run(service.start())
        typer.echo(f"notes repository ready at {service.root}")

    @app.command("reindex")
    def reindex() -> None:
        """Rebuild the search index from the working tree."""
        service = make_service()

        async def run() -> int:
            await service.start()
            count = await service.reindex()
            engine = getattr(service.index, "engine", None)
            if engine is not None:
                await engine.dispose()
            return count

        typer.echo(f"indexed {asyncio.run(run())} notes")

    return app
