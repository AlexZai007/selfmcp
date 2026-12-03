"""``selfmcp profile ...`` admin commands (server CLI = owner)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from selfmcp_server.modules.profile.store import DiskProfileStore, ProfileTooLarge


def build_cli(make_store: Callable[[], DiskProfileStore]) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Owner profile (PROFILE.md).")

    @app.command("show")
    def show(summary: Annotated[bool, typer.Option(help="Only what instructions get")]
             = False) -> None:
        """Print the profile (or its summary)."""
        store = make_store()
        text = asyncio.run(store.summary(2000)) if summary \
            else asyncio.run(store.full()).text
        typer.echo(text or "(no profile yet)")

    @app.command("set")
    def set_(file: Annotated[Path, typer.Argument(help="Markdown file, e.g. a CLAUDE.md")]
             ) -> None:
        """Replace the profile with the file's text (the old one is kept as PROFILE.prev.md)."""
        store = make_store()
        store.publish = None
        try:
            doc = asyncio.run(store.write(file.read_text(encoding="utf-8"), actor="owner"))
        except ProfileTooLarge as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"profile saved ({len(doc.text)} characters)")

    return app
