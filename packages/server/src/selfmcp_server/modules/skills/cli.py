"""``selfmcp skills ...`` admin commands (server CLI = owner)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from selfmcp_core.contracts.skills import SkillInvalid
from selfmcp_server.modules.skills.store import DiskSkillStore


def build_cli(make_store: Callable[[], DiskSkillStore]) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Owner skills (<data>/skills).")

    @app.command("list")
    def list_() -> None:
        """List valid skills and the folders that were left out (with the reason)."""
        store = make_store()
        store.device_ids = None  # no DB needed to list

        async def run() -> None:
            for s in await store.list():
                hide = " [hide when not applicable]" if s.hide_when_not_applicable else ""
                typer.echo(f"{s.name}: {s.trigger}{hide}")
            for name, why in store.problems().items():
                typer.echo(f"left out {name}: {why}", err=True)

        asyncio.run(run())

    @app.command("add")
    def add(name: str, file: Annotated[Path, typer.Argument(help="SKILL.md to install")]
            ) -> None:
        """Create or replace a skill's SKILL.md (checked before it is written)."""
        store = make_store()
        store.device_ids = None
        store.publish = None  # the running app picks the change up on its next rescan
        try:
            skill = asyncio.run(store.write(name, file.read_text(encoding="utf-8")))
        except SkillInvalid as exc:
            typer.echo(f"invalid skill: {exc}", err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"skill {skill.name} saved")

    return app
