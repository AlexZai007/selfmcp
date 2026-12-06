"""Minimal usage statistics, the sending side (PLAN M6; ARCH §12.2, S23; ADR 0074 #6,
ADR 0075, ADR 0105). Docs: ``docs/TELEMETRY.md``.

``register(ctx)`` adds an hourly loop that sends the heartbeat and at most one daily
payload per UTC day to the collector, and ``selfmcp telemetry show|last|rotate-id``.
Nothing is gathered or sent before the wizard's choice (``<data>/setup/state.json``), with
``SELFMCP_TELEMETRY=0``, or with ``SELFMCP_TELEMETRY_ENDPOINT`` set to empty (the default
is the project's collector, ``DEFAULT_ENDPOINT``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.stats import DEFAULT_ENDPOINT, HeartbeatInputs, StatsInputs
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST, collect, collect_heartbeat
from selfmcp_server.modules.telemetry.reporter import (
    MemoryBeatStore,
    MemoryReportStore,
    Reporter,
)

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["ALLOW_LIST", "Reporter", "TelemetryAdmin", "TelemetrySettings",
           "build_reporter", "check_endpoint", "register", "wizard_choice"]

log = logging.getLogger(__name__)


class TelemetrySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_TELEMETRY_", extra="ignore",
                                      frozen=True)

    # collector base URL (ADR 0105); empty turns sending off
    endpoint: str | None = DEFAULT_ENDPOINT
    interval_s: float = 3600.0
    timeout_s: float = 10.0
    host_os: str | None = None  # Local mode: the installer passes the host OS family
    # SelfMCP Cloud sets this on each tenant's server: heartbeat mode "cloud-tenant"
    tenant: bool = False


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

    async def gather_beat() -> HeartbeatInputs:
        mode = "cloud-tenant" if mine.tenant else settings.mode
        return await collect_heartbeat(ctx.engine, mode=mode,  # type: ignore[arg-type]
                                       now=ctx.clock.now())

    async def send(url: str, body: bytes) -> int:
        return await _post(url, body, mine.timeout_s)

    store: object
    beats: object
    if pg:
        from selfmcp_server.modules.telemetry.store import PgBeatStore, PgReportStore

        store, beats = PgReportStore(ctx.engine), PgBeatStore(ctx.engine)
    else:
        store, beats = MemoryReportStore(), MemoryBeatStore()
    return Reporter(collect=gather, store=store, send=send,  # type: ignore[arg-type]
                    choice=lambda: wizard_choice(settings.data_dir),
                    env_enabled=settings.telemetry, endpoint=endpoint,
                    allow_list=ALLOW_LIST, clock=ctx.clock,
                    beat_collect=gather_beat, beats=beats)  # type: ignore[arg-type]


def register(ctx: AppContext) -> None:
    import typer

    mine = TelemetrySettings()
    reporter = build_reporter(ctx, mine)
    cli = typer.Typer(no_args_is_help=True, help="Minimal usage statistics (docs/TELEMETRY.md).")

    @cli.command("show")
    def show() -> None:
        """Print today's payload and the next heartbeat (nothing is stored or sent)."""
        async def both() -> tuple[bytes, bytes | None]:
            return await reporter.preview(), await reporter.preview_beat()

        daily, beat = asyncio.run(both())
        typer.echo(daily.decode())
        if beat is not None:
            typer.echo(beat.decode())
        typer.echo(f"sending: {'on' if reporter.enabled() else 'off'}", err=True)

    @cli.command("last")
    def last() -> None:
        """Print the last stored payload and the last heartbeat exactly as sent."""
        rep = asyncio.run(reporter.store.last())
        typer.echo(rep.payload.decode() if rep else "nothing stored yet")
        if reporter.beats is not None:
            beat = asyncio.run(reporter.beats.last())
            typer.echo(beat.body.decode() if beat else "no heartbeat sent yet")

    @cli.command("rotate-id")
    def rotate_id() -> None:
        """Replace the heartbeat's random install id with a fresh one."""
        if reporter.beats is not None:
            asyncio.run(reporter.beats.rotate())
        typer.echo("install id replaced")

    ctx.add_cli(cli, "telemetry")
    # the panel's statistics screen (ADR 0105)
    ctx.provide("telemetry", TelemetryAdmin(reporter, ctx.settings.data_dir))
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


class TelemetryAdmin:
    """What the panel's statistics screen reads and changes (ADR 0105): the send rule's
    three inputs, the last bytes sent, a preview of the next ones, the owner's choice and
    the install id rotation."""

    def __init__(self, reporter: Reporter, data_dir: Path) -> None:
        self.reporter = reporter
        self.data_dir = data_dir

    def status(self) -> dict[str, object]:
        r = self.reporter
        return {"enabled": r.enabled(), "choice": r.choice(), "env_enabled": r.env_enabled,
                "endpoint": r.endpoint}

    async def last_daily(self) -> object:
        return await self.reporter.store.last()

    async def last_beat(self) -> object:
        return await self.reporter.beats.last() if self.reporter.beats is not None else None

    async def previews(self) -> tuple[bytes | None, bytes | None]:
        return await self.reporter.preview(), await self.reporter.preview_beat()

    async def set_choice(self, on: bool) -> None:
        from selfmcp_server.setup_api.store import SetupStore

        def put(d: dict[str, object]) -> None:
            d["statistics"] = on

        await SetupStore(self.data_dir / "setup").update(put)

    async def rotate(self) -> None:
        if self.reporter.beats is not None:
            await self.reporter.beats.rotate()
