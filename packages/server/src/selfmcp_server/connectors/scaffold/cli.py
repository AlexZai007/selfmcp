"""CLI: ``selfmcp connector push|scaffold-*|registry-*`` (ADR 0057).

Approvals without a factor work only in the dev and test profiles; elsewhere the CLI asks
for the owner's authenticator code and goes through the approvals service (as the outbox
CLI does). ``push`` runs on a device and talks to the server over HTTPS.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import typer

from selfmcp_core.contracts.approvals import ApprovalError, TotpProof
from selfmcp_core.contracts.scaffold import ScaffoldRefused

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.connectors.scaffold import ScaffoldModule

T = TypeVar("T")


def attach(app: typer.Typer, ctx: AppContext, module: Callable[[], ScaffoldModule]) -> None:
    def run(fn: Callable[[], Awaitable[T]]) -> T:
        async def wrapped() -> T:
            try:
                return await fn()
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()

        try:
            return asyncio.run(wrapped())
        except (ScaffoldRefused, ApprovalError) as e:
            typer.echo(f"{getattr(e, 'code', 'error')}: {e}", err=True)
            raise typer.Exit(1) from None

    async def token_for(action: str, target: str) -> Any:
        m = module()
        if m.allow_cli:
            return None
        approvals = ctx.services.approvals
        if approvals is None:
            raise ScaffoldRefused("approval_required", "approvals are not available")
        code = typer.prompt("Authenticator code", hide_input=True).replace(" ", "")
        ch = await approvals.challenge(action, target)
        return await approvals.verify(ch.id, TotpProof(code))

    def out(obj: Any) -> None:
        typer.echo(json.dumps(obj, ensure_ascii=False, indent=2, default=str))

    @app.command("push")
    def push(folder: Annotated[Path, typer.Argument(help="Connector folder with "
                                                    "selfmcp.connector.yaml")],
             server: Annotated[str, typer.Option(help="Server base URL",
                                                 envvar="SELFMCP_SERVER")] = "",
             token_env: Annotated[str, typer.Option(
                 help="Env var holding an owner token with connectors:write")
             ] = "SELFMCP_TOKEN") -> None:  # noqa: S107  (an env var name)
        """Upload a connector folder for review (trust user); nothing installs yet."""
        from selfmcp_server.connectors.scaffold.push import push_folder

        token = os.environ.get(token_env) or typer.prompt("Owner token", hide_input=True)
        base = server or ctx.settings.public_url
        out(run(lambda: push_folder(folder, base, token)))

    @app.command("scaffold-list")
    def scaffold_list() -> None:
        """AI-scaffolded connector projects."""
        rows = run(lambda: module().service.projects())
        out([{"name": p.name, "language": p.language, "head": p.head_sha,
              "approved": p.approved_sha} for p in rows])

    @app.command("scaffold-reviews")
    def scaffold_reviews() -> None:
        """Install reviews waiting for the owner (scaffolded and pushed connectors)."""
        out([r.summary() for r in module().service.pending()])

    @app.command("scaffold-review")
    def scaffold_review(review_id: str) -> None:
        """Show one review: manifest, effects, egress and the full diff."""
        r = module().service.review(review_id)
        out({**r.summary(), "manifest": r.manifest})
        if r.diff:
            typer.echo(r.diff)

    @app.command("scaffold-approve")
    def scaffold_approve(
            review_id: str,
            accept_effects: Annotated[bool, typer.Option(
                "--accept-effects",
                help="Take the effects the manifest declares (read/write). Without it "
                     "every tool of this connector stays `send` (a draft).")] = False,
    ) -> None:
        """Install a reviewed connector (asks for an authenticator code outside dev)."""
        async def go() -> Any:
            token = await token_for("connector.install", review_id)
            r = await module().service.approve(review_id, token,
                                               accept_effects=accept_effects)
            return {"review_id": r.id, "status": r.status, **r.result}

        out(run(go))

    @app.command("scaffold-reject")
    def scaffold_reject(review_id: str) -> None:
        r = run(lambda: module().service.reject(review_id))
        out({"review_id": r.id, "status": r.status})

    @app.command("registry-allow")
    def registry_allow(host: str) -> None:
        """Allow pulls from a third-party OCI registry host (registry.allow)."""
        async def go() -> list[str]:
            reg = module().registries
            await reg.allow(host, await token_for("registry.allow", host.strip().lower()))
            return await reg.approved()

        out(run(go))

    def builder() -> Any:
        b = module().builder
        if b is None:
            raise ScaffoldRefused("unavailable", "builds need the orchestrator "
                                  "(SELFMCP_CONNECTORS_ORCHESTRATOR_URL)")
        return b

    @app.command("build")
    def build(connector_id: str) -> None:
        """Dockerfile build of a git/local connector: shows the Dockerfile, asks for the
        connector.build approval, then runs rootless BuildKit (never for trust ai)."""
        from selfmcp_core.contracts.scaffold import BuildRequest

        async def go() -> Any:
            b = builder()
            p = await b.preview(connector_id)
            typer.echo(f"--- Dockerfile ({p.dockerfile_sha256[:12]}) ---\n{p.dockerfile}")
            token = await token_for("connector.build", p.approval_target)
            res = await b.build(BuildRequest(connector_id=connector_id,
                                             context_sha256=p.context_sha256), approval=token)
            return {"connector": connector_id, "image": res.image_digest,
                    "next": "selfmcp connector retry-install <instance> (the install "
                            "now picks up this image)"}

        out(run(go))

    @app.command("registry-list")
    def registry_list() -> None:
        out(run(lambda: module().registries.approved()))

    @app.command("registry-revoke")
    def registry_revoke(host: str) -> None:
        out({"revoked": run(lambda: module().registries.revoke(host))})
