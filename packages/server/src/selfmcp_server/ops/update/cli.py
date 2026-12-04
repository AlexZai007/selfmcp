"""``selfmcp ops ...``: what the updater runs in the app container (ADR 0076). Every
command prints one JSON object; secrets arrive on stdin and leave on stdout only.

    maintenance on|off|status [--reason update|restore|import]
    health-prepare             (old version) tokens + running service instances
    health                     (new version) stdin: the probe; one pass of every check
    health-cleanup             stdin: {"connections": [...]}; revokes the health grants
    runners stop|resume        every connector runner / every service instance
    record-update              stdin: a finished run -> update_run
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any

import typer

from selfmcp_core.contracts.updater import Maintenance

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

STDIN_CAP = 64 * 1024


def _out(obj: Any) -> None:
    typer.echo(json.dumps(obj, sort_keys=True, default=str))


def _stdin() -> dict[str, Any]:
    raw = sys.stdin.read(STDIN_CAP + 1) if not sys.stdin.isatty() else ""
    if len(raw) > STDIN_CAP:
        raise typer.BadParameter("stdin is too large")
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise typer.BadParameter("stdin must be a JSON object")
    return data


def _run[T](coro: Callable[[], Awaitable[T]]) -> T:
    return asyncio.run(coro())  # type: ignore[arg-type]


def build_ops_cli(ctx: AppContext) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Operations the updater runs (M6).")
    runners = typer.Typer(no_args_is_help=True, help="Connector runners around an update.")
    app.add_typer(runners, name="runners")

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        from selfmcp_core.db.engine import create_engine, session_factory

        engine = create_engine(ctx.settings)
        try:
            yield session_factory(engine)
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def auth() -> AsyncIterator[Any]:
        from selfmcp_server.auth import AuthService, get_service
        from selfmcp_server.auth.store_sql import SqlAuthStore

        svc = get_service(ctx)
        if not isinstance(svc.store, SqlAuthStore):
            yield svc
            return
        async with sessions() as sf:
            yield AuthService(ctx.settings, svc.config, SqlAuthStore(lambda: sf), svc.clock,
                              fetcher=svc.clients.fetcher)

    @asynccontextmanager
    async def connectors() -> AsyncIterator[Any]:
        try:
            from selfmcp_server.connectors import module_source

            src = module_source(ctx)
        except (ImportError, KeyError):
            yield None
            return
        async with src() as mod:
            yield mod

    @app.command("maintenance")
    def maintenance(
        action: Annotated[str, typer.Argument(help="on | off | status")],
        reason: Annotated[str, typer.Option()] = "update",
    ) -> None:
        """Turn maintenance mode on or off (tool calls answer "try again in 2 min")."""
        from datetime import UTC, datetime

        from selfmcp_server.ops.update.maintenance import MaintenanceGuard

        if action not in ("on", "off", "status") or reason not in ("update", "restore",
                                                                   "import"):
            raise typer.BadParameter("action: on|off|status; reason: update|restore|import")

        async def go() -> Maintenance:
            async with sessions() as sf:
                g = MaintenanceGuard(lambda: sf, ttl_s=0)
                if action != "status":
                    await g.set(Maintenance(on=True, reason=reason,  # type: ignore[arg-type]
                                            since=datetime.now(UTC))
                                if action == "on" else Maintenance(on=False))
                return await g.current()
        _out(_run(go).to_json())

    @app.command("health-prepare")
    def health_prepare() -> None:
        """Grants and the service list for the next health gate (run in the old version)."""
        from selfmcp_server.ops.update.health import prepare

        async def go() -> dict[str, Any]:
            async with auth() as svc, connectors() as mod:
                return await prepare(svc, mod, getattr(ctx.services, "vault", None))
        _out(_run(go))

    @app.command("health")
    def health() -> None:
        """One pass of every health check against this container's server."""
        from selfmcp_server.ops.update.health import run
        from selfmcp_server.ops.update.runners import runner_state

        probe = _stdin()

        async def go() -> dict[str, Any]:
            async with connectors() as mod:
                status = None
                if mod is not None and mod.runner is not None:
                    async def status(iid: str) -> str:
                        return await runner_state(mod, iid)
                return await run(probe, base=f"http://127.0.0.1:{ctx.settings.port}",
                                 status=status, vault=getattr(ctx.services, "vault", None))
        out = _run(go)
        _out(out)
        if not out["ok"]:
            raise typer.Exit(1)

    @app.command("health-cleanup")
    def health_cleanup() -> None:
        """Revoke the health grants (stdin: {"connections": [...]})."""
        from selfmcp_server.ops.update.health import cleanup

        conns = [str(c) for c in _stdin().get("connections") or []][:10]

        async def go() -> list[str]:
            async with auth() as svc:
                return await cleanup(svc, conns)
        _out({"revoked": _run(go)})

    @runners.command("stop")
    def runners_stop() -> None:
        """Stop every connector runner through the orchestrator."""
        from selfmcp_server.ops.update.runners import stop_all

        async def go() -> list[str]:
            async with connectors() as mod:
                return await stop_all(mod)
        _out({"stopped": _run(go)})

    @runners.command("resume")
    def runners_resume() -> None:
        """Start every service instance whose state is running again."""
        from selfmcp_server.ops.update.runners import resume_services

        async def go() -> tuple[list[str], dict[str, str]]:
            async with connectors() as mod:
                return await resume_services(mod)
        started, failed = _run(go)
        _out({"started": started, "failed": failed})
        if failed:
            raise typer.Exit(1)

    @app.command("record-update")
    def record_update() -> None:
        """Copy a finished update run into update_run (stdin: the run)."""
        from selfmcp_server.ops.update.history import record

        data = _stdin()

        async def go() -> str:
            async with sessions() as sf:
                return await record(sf, data)
        _out({"recorded": _run(go)})

    return app
