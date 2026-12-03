"""``selfmcp notes-git token``: the static token for ``/git/notes.git`` (ADR 0050 #10).

Scope exactly ``git`` (``contracts.scopes.validate_grant``: only alone), owner, no device.
Issued only here (server shell = owner) and, from M5, by the installer wizard; never by
the OAuth consent page and never through MCP. Revoke it like any connection
(``selfmcp token revoke <connection id>``).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from selfmcp_core.contracts.notes_git import GIT_PATH, GIT_SCOPE
from selfmcp_core.contracts.scopes import validate_grant

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.auth.service import AuthService


async def issue_git_token(svc: AuthService, *, label: str = "notes git remote",
                          expires: str = "365d") -> tuple[str, uuid.UUID]:
    """Static token with scope set ``{git}``; returns (token, connection id)."""
    from selfmcp_server.auth.crypto import new_token, parse_duration, token_hash
    from selfmcp_server.auth.records import ConnectionRec, TokenRec

    scopes = sorted(validate_grant({GIT_SCOPE}))
    ttl = parse_duration(expires)
    if ttl <= timedelta(0) or ttl > timedelta(days=svc.config.static_max_days):
        raise ValueError(f"expiry must be positive and at most {svc.config.static_max_days}d")
    label = label.strip()[:80] or "notes git remote"
    now = svc.clock.now()
    conn = ConnectionRec(id=uuid.uuid4(), label=label, family="other", mode="compact",
                         scopes=scopes, created_at=now)
    raw = new_token("static")
    await svc.store.create_connection(conn)
    await svc.store.insert_token(TokenRec(
        hash=token_hash(raw), kind="static", connection_id=conn.id, resource=svc.resource,
        scopes=scopes, created_at=now, expires_at=now + ttl))
    await svc.store.log_event("notes_git_token", ok=True, detail=f"conn={conn.id}")
    return raw, conn.id


@asynccontextmanager
async def _auth(ctx: AppContext) -> AsyncIterator[AuthService]:
    """CLI commands run in their own event loop, so a SQL store gets a fresh engine."""
    from selfmcp_server.auth import get_service
    from selfmcp_server.auth.service import AuthService
    from selfmcp_server.auth.store_sql import SqlAuthStore

    svc = get_service(ctx)
    if not isinstance(svc.store, SqlAuthStore):
        yield svc
        return
    from selfmcp_core.db.engine import create_engine, session_factory

    engine = create_engine(ctx.settings)
    sessions = session_factory(engine)
    try:
        yield AuthService(ctx.settings, svc.config, SqlAuthStore(lambda: sessions), svc.clock,
                          fetcher=svc.clients.fetcher)
    finally:
        await engine.dispose()


def build_cli(ctx: AppContext) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Owner git remote for notes (Obsidian).")

    @app.command("token")
    def token(
        expires: Annotated[str, typer.Option(help="Lifetime, e.g. 365d")] = "365d",
        label: Annotated[str, typer.Option(help="Connection name")] = "notes git remote",
        token_file: Annotated[Path | None, typer.Option(help="Write the token here (0600) "
                                                        "instead of printing it")] = None,
    ) -> None:
        """Create the git token (scope exactly 'git'). Shown once."""
        from selfmcp_server.auth.cli import write_secret_file

        async def run() -> tuple[str, uuid.UUID]:
            async with _auth(ctx) as svc:
                return await issue_git_token(svc, label=label, expires=expires)

        try:
            raw, conn = asyncio.run(run())
        except (KeyError, ValueError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        url = ctx.settings.public_url.rstrip("/") + GIT_PATH
        typer.echo(f"remote: {url}  (user name: anything; password: the token)", err=True)
        typer.echo(f"connection: {conn}", err=True)
        if token_file:
            write_secret_file(token_file, raw + "\n")
            typer.echo(f"token written to {token_file}", err=True)
        else:
            typer.echo(raw)

    return app
