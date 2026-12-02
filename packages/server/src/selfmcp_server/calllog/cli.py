"""CLI: ``selfmcp stats`` and ``selfmcp calllog ensure-partitions``."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

import typer

from selfmcp_server.calllog import stats as stats_mod
from selfmcp_server.calllog.settings import CallLogSettings
from selfmcp_server.calllog.writer import ensure_partitions

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext


def build(ctx: AppContext) -> tuple[typer.Typer, Callable[..., None]]:
    group = typer.Typer(no_args_is_help=True, help="Tool call log maintenance.")

    def stats(
        since: Annotated[str, typer.Option(help="Window, e.g. 7d, 24h, 30m")] = "7d",
        limit: Annotated[int, typer.Option(help="Rows per section")] = 10,
        include_eval: Annotated[bool, typer.Option(help="Include eval-run calls")] = False,
        as_json: Annotated[bool, typer.Option("--json", help="JSON output")] = False,
    ) -> None:
        """Top tools, errors and p50/p95 latency by client family."""
        try:
            start = datetime.now(UTC) - stats_mod.parse_since(since)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc

        async def run() -> stats_mod.Stats:
            try:
                return await stats_mod.collect(ctx.engine, start, limit=limit,
                                               include_eval=include_eval)
            finally:
                await ctx.engine.dispose()

        st = asyncio.run(run())
        typer.echo(json.dumps(st.as_dict(), default=str, indent=2) if as_json
                   else stats_mod.render(st))

    @group.command("ensure-partitions")
    def ensure() -> None:
        """Create tool_call month partitions ahead of time (idempotent)."""
        months = CallLogSettings().partition_months_ahead

        async def run() -> list[str]:
            try:
                return await ensure_partitions(ctx.engine, months)
            finally:
                await ctx.engine.dispose()

        for name in asyncio.run(run()):
            typer.echo(name)

    return group, stats
