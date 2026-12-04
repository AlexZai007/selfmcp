"""``selfmcp token ...`` and ``selfmcp admin bootstrap`` (PLAN WS2)."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Annotated, TypeVar

import typer

from selfmcp_server.auth.service import AuthService

T = TypeVar("T")
ServiceSource = Callable[[], AbstractAsyncContextManager[AuthService]]


def _run[T](source: ServiceSource, fn: Callable[[AuthService], Awaitable[T]]) -> T:
    async def main() -> T:
        async with source() as svc:
            return await fn(svc)

    return asyncio.run(main())


def write_secret_file(path: Path, content: str) -> None:
    """Atomic write, mode 0600 (best effort on Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, path)


def build_token_cli(source: ServiceSource) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Static bearer tokens and connections.")

    @app.command("create")
    def create(
        label: Annotated[str, typer.Option(help="Connection name shown in lists")],
        mode: Annotated[str, typer.Option(help="full | compact")] = "compact",
        expires: Annotated[str, typer.Option(help="Lifetime, e.g. 90d (max 365d)")] = "90d",
        family: Annotated[str, typer.Option(help="claude-code|claude-web|codex|other")] = "other",
        scopes: Annotated[str, typer.Option(help="Preset: full | read-only | custom")] = "full",
        scope: Annotated[list[str] | None, typer.Option(
            help="With --scopes custom: one granular scope, repeatable")] = None,
        upstream: Annotated[list[str] | None, typer.Option(
            help="Limit to these instance ids or namespaces, repeatable (default: all)")] = None,
        eval_run_id: Annotated[str | None, typer.Option(help="Tag calls for the eval")] = None,
        token_file: Annotated[Path | None, typer.Option(help="Write the token here (0600) "
                                                        "instead of printing it")] = None,
    ) -> None:
        """Create a static token. It is shown once; only its SHA-256 is stored."""
        try:
            issued = _run(source, lambda svc: svc.create_static_token(
                label=label, mode=mode, expires=expires, family=family, preset=scopes,
                eval_run_id=eval_run_id, custom_scopes=scope, upstream_allow=upstream))
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        if token_file:
            write_secret_file(token_file, issued.token + "\n")
            typer.echo(f"token written to {token_file}", err=True)
        else:
            typer.echo(issued.token)
        typer.echo(f"connection {issued.connection.id} expires "
                   f"{issued.expires_at.isoformat(timespec='seconds')}", err=True)

    @app.command("list")
    def list_() -> None:
        """List connections (never shows tokens)."""
        async def go(svc: AuthService) -> list[str]:
            out = []
            for c in await svc.store.list_connections():
                exp = await svc.store.token_expiry(c.id)
                state = "revoked" if c.revoked_at else "active"
                out.append("\t".join([str(c.id), c.label, c.family, c.mode, state,
                                      exp.isoformat(timespec="seconds") if exp else "-",
                                      c.eval_run_id or "-"]))
            return out

        for line in _run(source, go):
            typer.echo(line)

    @app.command("revoke")
    def revoke(connection_id: Annotated[str, typer.Argument(help="Connection id")]) -> None:
        """Revoke a connection and every token of it, immediately."""
        try:
            cid = uuid.UUID(connection_id)
        except ValueError as exc:
            raise typer.BadParameter("not a connection id") from exc
        if not _run(source, lambda svc: svc.revoke_connection(cid)):
            typer.echo("no such connection", err=True)
            raise typer.Exit(1)
        typer.echo("revoked")

    return app


def build_admin_cli(source: ServiceSource) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Owner administration.")

    @app.command("bootstrap")
    def bootstrap(
        token_file: Annotated[Path, typer.Option(help="Where the installer token is kept")],
        login: Annotated[str, typer.Option(help="Owner login")] = "owner",
        password_file: Annotated[Path | None, typer.Option(help="File with the owner "
                                                           "password (creates the owner)")]
        = None,
        password_stdin: Annotated[bool, typer.Option(help="Read the password from stdin")]
        = False,
        label: Annotated[str, typer.Option(help="Token label")] = "installer",
        expires: Annotated[str, typer.Option(help="Token lifetime")] = "90d",
    ) -> None:
        """Idempotent first-run setup: owner (password + TOTP) and a static token file."""
        password = None
        if password_file is not None:
            password = password_file.read_text(encoding="utf-8").strip()
        elif password_stdin:
            password = sys.stdin.readline().strip()

        async def go(svc: AuthService) -> tuple[str | None, bool]:
            uri = None
            if password is not None and await svc.store.get_owner() is None:
                _, uri = await svc.owner.bootstrap(login, password)
            if token_file.exists():
                existing = token_file.read_text(encoding="utf-8").strip()
                if existing and await svc.lookup(existing) is not None:
                    return uri, False
            issued = await svc.create_static_token(label=label, expires=expires)
            write_secret_file(token_file, issued.token + "\n")
            return uri, True

        try:
            uri, wrote = _run(source, go)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        if uri:
            typer.echo("owner created; add this to your authenticator app (shown once):")
            typer.echo(uri)
        typer.echo(f"token file {'written' if wrote else 'kept (still valid)'}: {token_file}")

    @app.command("setup-token")
    def setup_token() -> None:
        """Print a new one-time owner-setup token for the installer (ADR 0071). It
        replaces the previous one and expires after two hours; it cannot sign in."""
        from selfmcp_server.setup_api.tokens import SetupTokens

        async def go(svc: AuthService) -> str:
            return SetupTokens(svc.settings.secrets_dir, clock=svc.clock).issue()

        typer.echo(_run(source, go))

    return app
