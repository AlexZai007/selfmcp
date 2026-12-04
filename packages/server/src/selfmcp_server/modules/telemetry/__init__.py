"""Minimal usage statistics, the sending side (PLAN M6; ARCH §12.2, S23; ADR 0074 #6,
ADR 0075). Docs: ``docs/TELEMETRY.md``.

``register(ctx)`` adds an hourly loop that sends at most one payload per UTC day through
the relay, and ``selfmcp telemetry show|last``. Nothing is gathered or sent before the
wizard's choice (``<data>/setup/state.json``), with ``SELFMCP_TELEMETRY=0``, or while no
endpoint is configured (``SELFMCP_TELEMETRY_ENDPOINT``; none is hosted yet, ADR 0002 Q4).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.stats import StatsInputs
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST, collect
from selfmcp_server.modules.telemetry.reporter import MemoryReportStore, Reporter

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["ALLOW_LIST", "Reporter", "TelemetrySettings", "build_reporter", "check_endpoint",
           "register", "wizard_choice"]

log = logging.getLogger(__name__)


class TelemetrySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_TELEMETRY_", extra="ignore",
                                      frozen=True)

    endpoint: str | None = None  # relay base URL, e.g. https://relay.example/ (Q4, B8)
    interval_s: float = 3600.0
    timeout_s: float = 10.0
    host_os: str | None = None  # Local mode: the installer passes the host OS family


def check_endpoint(endpoint: str | None, env: str) -> str | None:
    """The relay URL as configured; refused (at startup) when it is not ``https`` with a
    host in prod, or carries credentials, a query or a fragment (ADR 0084)."""
    if not endpoint:
        return None
    from urllib.parse import urlsplit

    u = urlsplit(endpoint)
    if u.scheme not in ("https", "http") or not u.hostname:
        raise RuntimeError("SELFMCP_TELEMETRY_ENDPOINT must be an http(s) URL with a host")
    if env == "prod" and u.scheme != "https":
        raise RuntimeError("SELFMCP_TELEMETRY_ENDPOINT must use https in prod")
    if u.username or u.password or u.query or u.fragment:
        raise RuntimeError("SELFMCP_TELEMETRY_ENDPOINT must not carry credentials, a query "
                           "or a fragment")
    return endpoint


def wizard_choice(data_dir: Path) -> bool | None:
    """The installer's statistics answer (setup API state), ``None`` before it."""
    try:
        st = json.loads((data_dir / "setup" / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    v = st.get("statistics") if isinstance(st, dict) else None
    return v if isinstance(v, bool) else None


async def _post(url: str, body: bytes, wait_s: float) -> int:
    import httpx

    async with httpx.AsyncClient(timeout=wait_s, follow_redirects=False) as client:
        r = await client.post(url, content=body, headers={"content-type": "application/json"})
        return r.status_code


def build_reporter(ctx: AppContext, mine: TelemetrySettings | None = None) -> Reporter:
    mine = mine or TelemetrySettings()
    settings = ctx.settings
    endpoint = check_endpoint(mine.endpoint, settings.env)
    pg = not settings.use_fakes

    async def gather() -> StatsInputs:
        return await collect(ctx.engine, mode=settings.mode, registered=ctx.registered,
                             now=ctx.clock.now(), host_os=mine.host_os)

    async def send(url: str, body: bytes) -> int:
        return await _post(url, body, mine.timeout_s)

    store: object
    if pg:
        from selfmcp_server.modules.telemetry.store import PgReportStore

        store = PgReportStore(ctx.engine)
    else:
        store = MemoryReportStore()
    return Reporter(collect=gather, store=store, send=send,  # type: ignore[arg-type]
                    choice=lambda: wizard_choice(settings.data_dir),
                    env_enabled=settings.telemetry, endpoint=endpoint,
                    allow_list=ALLOW_LIST, clock=ctx.clock)


def register(ctx: AppContext) -> None:
    import typer

    mine = TelemetrySettings()
    reporter = build_reporter(ctx, mine)
    cli = typer.Typer(no_args_is_help=True, help="Minimal usage statistics (docs/TELEMETRY.md).")

    @cli.command("show")
    def show() -> None:
        """Print the payload today's report would carry (nothing is stored or sent)."""
        typer.echo(asyncio.run(reporter.preview()).decode())
        typer.echo(f"sending: {'on' if reporter.enabled() else 'off'}", err=True)

    @cli.command("last")
    def last() -> None:
        """Print the last stored payload exactly as sent."""
        rep = asyncio.run(reporter.store.last())
        typer.echo(rep.payload.decode() if rep else "nothing stored yet")

    ctx.add_cli(cli, "telemetry")
    if ctx.settings.use_fakes or ctx.settings.env == "test":
        return
    tasks: list[asyncio.Task[None]] = []

    async def loop() -> None:
        while True:
            try:
                await reporter.tick()
            except Exception:
                log.warning("statistics: tick failed", exc_info=True)
            await asyncio.sleep(mine.interval_s)

    async def startup() -> None:
        tasks.append(asyncio.get_running_loop().create_task(loop()))

    async def shutdown() -> None:
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        tasks.clear()

    ctx.on_startup(startup)
    ctx.on_shutdown(shutdown)
