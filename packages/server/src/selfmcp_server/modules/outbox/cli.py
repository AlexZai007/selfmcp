"""``selfmcp outbox list|show|approve|reject|sweep``.

``approve`` without a factor works only in the dev and test profiles. Everywhere else it
asks for the owner's authenticator code and approves through the approvals service, exactly
like the ``/i/<id>`` page; an environment variable cannot stand in for the owner."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import typer

from selfmcp_core.contracts import Approval
from selfmcp_core.contracts.approvals import ApprovalError, TotpProof
from selfmcp_server.modules.outbox.service import ACTION, OutboxError, OutboxService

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
                    "title": d.title, "instance": d.upstream_id, "tainted": d.tainted,
                    "expires_at": d.expires_at.isoformat(), "result": d.result,
                    "preview": await outbox().preview(draft_id)}

        typer.echo(json.dumps(run(go), ensure_ascii=False, indent=2, default=str))

    def decide(draft_id: str, approve: bool) -> None:
        svc = outbox()
        code: str | None = None
        if approve and not svc.allow_cli:
            if svc._approvals() is None:
                typer.echo("approval_required: approvals are not available in this "
                           "configuration; a draft is approved on its approve page", err=True)
                raise typer.Exit(1)
            code = typer.prompt("Authenticator code", hide_input=True).replace(" ", "")

        async def go() -> str:
            approval = Approval(method="cli", decided_by="owner-cli",
                                decided_at=svc.clock.now(), approve=approve)
            if code is not None:
                approvals = svc._approvals()
                if approvals is None:
                    raise OutboxError("approvals are not available in this configuration")
                challenge = await approvals.challenge(ACTION, draft_id)
                token = await approvals.verify(challenge.id, TotpProof(code))
                approval = Approval.from_token(token)
            await svc.approve(draft_id, approval)
            d = await svc.get(draft_id)
            return d.status if d else "unknown"

        try:
            status = run(go)
        except (OutboxError, ApprovalError) as exc:
            typer.echo(f"{exc.code}: {exc}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"{draft_id}: {status}")
        if status == "failed":
            raise typer.Exit(2)

    @app.command()
    def sweep() -> None:
        """Run one pass of the expiry job (expire, remind, close interrupted sends)."""
        r = run(lambda: outbox().sweep())
        typer.echo(f"expired {len(r.expired)}, expiring {len(r.expiring)}, "
                   f"interrupted {len(r.interrupted)}, revoked {len(r.revoked)}")

    @app.command()
    def approve(draft_id: str) -> None:
        """Approve and execute a draft now (asks for an authenticator code outside dev)."""
        decide(draft_id, True)

    @app.command()
    def reject(draft_id: str) -> None:
        """Reject a draft (it is never sent)."""
        decide(draft_id, False)

    return app
