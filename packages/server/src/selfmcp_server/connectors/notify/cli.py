"""``selfmcp connector notify-*``: the owner's sink switches until the panel exists (M3)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Any

import typer

from selfmcp_server.connectors.notify.model import ENABLE_WARNING
from selfmcp_server.connectors.notify.service import NotifyService

Run = Callable[[Callable[[NotifyService], Any]], Any]
Out = Callable[[Any], None]


def add_notify_commands(app: typer.Typer, run: Run, out: Out) -> None:
    """``run(fn)`` awaits ``fn(service)`` inside the CLI's module context."""

    @app.command("notify-list")
    def notify_list() -> None:
        """Instances that can deliver notifications, and whether each one is enabled."""
        async def go(svc: NotifyService) -> None:
            out(await svc.options())
        run(go)

    @app.command("notify-enable")
    def notify_enable(
        instance: str,
        yes: Annotated[bool, typer.Option("--yes", help="Confirm the warning.")] = False,
        previews: Annotated[bool | None, typer.Option(
            "--previews/--no-previews",
            help="Also send message content (default: on for first-party sinks only).",
        )] = None,
    ) -> None:
        """Let one instance receive SelfMCP notifications."""
        if not yes:
            typer.echo(ENABLE_WARNING, err=True)
            if not typer.confirm("Enable?", default=False):
                raise typer.Exit(1)

        async def go(svc: NotifyService) -> None:
            inst = await svc.enable(instance, accept_warning=True, previews=previews)
            res = {"instance": inst.id, "enabled": True, "previews": inst.notify_previews}
            if svc.links_note:
                res["note"] = svc.links_note
            out(res)
        run(go)

    @app.command("notify-disable")
    def notify_disable(instance: str) -> None:
        async def go(svc: NotifyService) -> None:
            await svc.disable(instance)
            out({"instance": instance, "enabled": False})
        run(go)

    @app.command("notify-test")
    def notify_test(instance: str) -> None:
        """Send a test notification (title and a link to this server) to one sink."""
        async def go(svc: NotifyService) -> None:
            res = asdict(await svc.test(instance))
            if svc.links_note:
                res["note"] = svc.links_note
            out(res)
        run(go)
