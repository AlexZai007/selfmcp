"""``selfmcp backup ...`` (ADR 0078). Run in the app container, by the backup job on the
host and by ``selfmcp-install restore`` over SSH. Shell access on the server is the owner.

    plan [--json]        the runner's plan (credentials included: pipe it to the runner)
    plan --volumes       only the Docker volumes the runner must mount (no secrets)
    record               a runner result (JSON on stdin) into ``backup_run``
    status               last backup and check
    wrap-keys            seal the server keys under VK now (vault must be unlocked)
    restore-keys         unlock the vault (password or recovery phrase on stdin as JSON)
                         and install the keys from ``secrets/server.key.wrapped``
    close-drafts         after a restore: close every draft left pending or sending in
                         the restored database (it may have gone out after the snapshot)
    reinstall-connectors build every local connector again from its pinned source
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import typer

from selfmcp_server.ops.backup import keys as k
from selfmcp_server.ops.backup import service as svc

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

T = TypeVar("T")


def build_cli(ctx: AppContext) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Backups (restic) and the app side of a "
                                                 "restore.")

    def run(fn: Callable[[], Coroutine[Any, Any, T]]) -> T:
        try:
            return asyncio.run(fn())
        except svc.BackupNotConfigured as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(3) from exc

    def out(obj: Any) -> None:
        typer.echo(json.dumps(obj, sort_keys=True, default=str))

    def vault() -> Any:
        v = ctx.services.vault
        if v is None:
            typer.echo("error: this server runs without vaultd", err=True)
            raise typer.Exit(2)
        return v

    @app.command("plan")
    def plan(json_out: Annotated[bool, typer.Option("--json")] = True,
             volumes: Annotated[bool, typer.Option("--volumes")] = False) -> None:
        """Print the runner's plan (holds credentials: only ever pipe it to the runner)."""
        if volumes:  # one `<volume>:<mount>` per line, for `docker run -v` in sh
            for v in run(lambda: svc.backup_volumes(ctx)):
                typer.echo(f"{v['volume']}:/data/connectors/volumes/{v['instance']}/"
                           f"{v['name']}")
            return
        out(run(lambda: svc.build_plan(ctx)))

    @app.command("record")
    def record() -> None:
        """Store a runner result (one JSON object on stdin) in the run history."""
        raw = sys.stdin.read(1024 * 1024).strip().splitlines()
        if not raw:
            raise typer.BadParameter("no runner result on stdin")
        result = json.loads(raw[-1])
        if "id" not in result:
            typer.echo(f"error: the runner failed: {result.get('error', 'unknown')}", err=True)
            raise typer.Exit(1)
        run(lambda: svc.record(ctx, result))
        out({"recorded": result["id"], "state": result.get("state")})

    @app.command("status")
    def status() -> None:
        """Last backup, last successful backup, last check."""
        out(svc.summarize(run(lambda: svc.history(ctx))))

    @app.command("wrap-keys")
    def wrap_keys() -> None:
        """Seal vaultd's server key and the app's key files under the vault key now."""
        async def go() -> dict[str, Any]:
            v = vault()
            try:
                return await k.wrap_keys(v, ctx.settings.secrets_dir)
            finally:
                closer = getattr(v, "close", None)
                if closer is not None:
                    await closer()

        try:
            out(run(go))
        except typer.Exit:
            raise
        except Exception as exc:
            typer.echo(f"error: {type(exc).__name__}: the vault must be unlocked", err=True)
            raise typer.Exit(1) from exc

    @app.command("restore-keys")
    def restore_keys(relock: Annotated[bool, typer.Option(
            "--relock", help="Lock first, so the given secret is what opens the vault")
            ] = False) -> None:
        """Unlock the restored vault with the password or the recovery phrase (stdin JSON
        ``{"password": ...}`` or ``{"recovery_phrase": ...}``), then install the keys."""
        from selfmcp_core.scrub import default_scrubber

        body = json.loads(sys.stdin.read(64 * 1024) or "{}")
        how = {key: str(body[key]) for key in ("password", "recovery_phrase") if body.get(key)}
        if len(how) != 1:
            raise typer.BadParameter("give exactly one of password, recovery_phrase")
        for v in how.values():
            default_scrubber.add_secret(v)

        secrets_dir = ctx.settings.secrets_dir

        async def go() -> dict[str, Any]:
            v = vault()
            marker = secrets_dir / k.RESTORE_MARKER
            # the keeper (app process) must not wrap this host's keys over the restored
            # file between unlock and unwrap: a marker it honours, and the restored file
            # read before the vault opens
            wrapped_path = secrets_dir / k.WRAPPED
            if not wrapped_path.is_file():
                raise FileNotFoundError(f"{k.WRAPPED} is not in the restored data")
            marker.write_text("restore-keys\n")
            try:
                wrapped = wrapped_path.read_bytes()
                if relock:
                    await v.lock("manual")
                st = await v.unlock(**how)
                res = await k.install_keys(v, secrets_dir, wrapped)
                after = await v.status()
            finally:
                marker.unlink(missing_ok=True)  # our own marker, not data
                closer = getattr(v, "close", None)
                if closer is not None:
                    await closer()
            return {"vault": st.state, "service_ready": after.service_ready,
                    "unlocked_with": next(iter(how)), **res}

        try:
            out(run(go))
        except typer.Exit:
            raise
        except Exception as exc:
            typer.echo(f"error: {type(exc).__name__}: {default_scrubber.scrub(str(exc))}",
                       err=True)
            raise typer.Exit(1) from exc

    @app.command("close-drafts")
    def close_drafts() -> None:
        """After a restore: close drafts left pending/sending by the snapshot (they may
        have been sent after it) and tell the owner in the Inbox."""
        out(run(lambda: svc.close_restored_drafts(ctx)))

    @app.command("reinstall-connectors")
    def reinstall() -> None:
        """Build every local-source connector again; the artifact must match its pin."""
        out(run(lambda: svc.reinstall_connectors(ctx)))

    return app
