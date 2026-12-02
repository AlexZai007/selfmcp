"""``selfmcp outbox list|show|approve|reject`` (M1 approval channel; M2: passkeys)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import typer

from selfmcp_core.contracts import Approval
from selfmcp_server.modules.outbox.service import OutboxError, OutboxService

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

T = TypeVar("T")


def build(ctx: AppContext) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Drafts of send actions awaiting the owner.")

    def outbox() -> OutboxService:
        svc = ctx.services.outbox
        if not isinstance(svc, OutboxService):
            raise typer.BadParameter("the outbox module is not active in this configuration")
        return svc

    def run(fn: Callable[[], Awaitable[T]]) -> T:
        async def wrapped() -> T:
            try:
                return await fn()
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()

        return asyncio.run(wrapped())

    @app.command("list")
    def list_cmd(
        status: Annotated[str, typer.Option(help="pending|sent|failed|rejected|all")] = "pending",
    ) -> None:
        """List drafts."""
        drafts = run(lambda: outbox().list(None if status == "all" else status))
        for d in drafts:
            typer.echo(f"{d.id}  {d.status:<9} {d.exposed_name}"
                       f"  expires {d.expires_at:%Y-%m-%d %H:%M}")
        if not drafts:
            typer.echo("no drafts")

    @app.command()
    def show(draft_id: str) -> None:
        """Show a draft and its (scrubbed) preview."""
        async def go() -> dict[str, Any]:
            d = await outbox().get(draft_id)
            if d is None:
                raise typer.BadParameter(f"unknown draft {draft_id}")
            return {"id": d.id, "status": d.status, "tool": d.exposed_name,
                    "expires_at": d.expires_at.isoformat(), "result": d.result,
                    "preview": await outbox().preview(draft_id)}

        typer.echo(json.dumps(run(go), ensure_ascii=False, indent=2, default=str))

    def decide(draft_id: str, approve: bool) -> None:
        async def go() -> str:
            svc = outbox()
            await svc.approve(draft_id, Approval(method="cli", decided_by="owner-cli",
                                                 decided_at=svc.clock.now(), approve=approve))
            d = await svc.get(draft_id)
            return d.status if d else "unknown"

        try:
            status = run(go)
        except OutboxError as exc:
            typer.echo(f"{exc.code}: {exc}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"{draft_id}: {status}")
        if status == "failed":
            raise typer.Exit(2)

    @app.command()
    def approve(draft_id: str) -> None:
        """Approve and execute a draft now."""
        decide(draft_id, True)

    @app.command()
    def reject(draft_id: str) -> None:
        """Reject a draft (it is never sent)."""
        decide(draft_id, False)

    return app
