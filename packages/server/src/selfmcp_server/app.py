"""App assembly: ``AppContext`` (the registration surface) and ``create_app()``.

Every workstream plugs in through ONE function in its own package::

    # selfmcp_server/<module>/__init__.py
    def register(ctx: AppContext) -> None:
        ctx.provide("catalog", MyCatalogStore(ctx))   # fill a contract slot
        ctx.include_router(router)                    # HTTP routes
        ctx.mount("/mcp", asgi_app)                   # sub-apps
        ctx.add_cli(token_cli, "token")               # `selfmcp token ...`
        ctx.jobs.task(name="mod.job")(fn)             # procrastinate tasks (worker)
        ctx.on_startup(coro_fn); ctx.on_shutdown(coro_fn)

Modules listed in ``DEFAULT_MODULES`` are imported if present and skipped otherwise,
so nobody edits this file to plug in. Order matters only for ``provide`` conflicts.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from selfmcp_core import __version__
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import (
    CallLog,
    CatalogStore,
    ConnectService,
    DeviceRegistry,
    Dispatcher,
    EventBus,
    Outbox,
    ProfileSource,
    SecretResolver,
    TieringEngine,
    ToolProvider,
    UpstreamRegistry,
)
from selfmcp_core.db.engine import create_engine, session_factory
from selfmcp_core.events import LocalEventBus, PgEventBus
from selfmcp_core.logging import configure_logging
from selfmcp_core.settings import Settings, get_settings

if TYPE_CHECKING:
    import procrastinate
    import typer

log = logging.getLogger(__name__)

# Registration order (owner workstream in brackets). Missing packages are skipped.
DEFAULT_MODULES: tuple[str, ...] = (
    "selfmcp_server.calllog",          # WS6  -> CallLog
    "selfmcp_server.modules.permissions",  # ADR 0096 -> permissions (what asks first)
    "selfmcp_server.auth",             # WS2  -> token_verifier, /oauth/*, /.well-known/*
    "selfmcp_server.devices",          # WS-C5 -> devices, wraps token_verifier, consent picker
    # before connectors (their secrets live in vaultd once it is on) and approvals
    "selfmcp_server.modules.vault",    # WS-Vault -> vault (vaultd client), vault_* tools
    "selfmcp_server.connectors",       # WS-C3 -> connectors (connect, cold-start hints)
    "selfmcp_server.connectors.scaffold",  # WS-Scaffold -> connectors_* tools, push, builds
    "selfmcp_server.catalog",          # WS3  -> CatalogStore
    "selfmcp_server.tiering",          # WS3  -> TieringEngine
    "selfmcp_server.modules.outbox",   # WS4  -> Outbox, Inbox (notices)
    "selfmcp_server.gateway",          # WS4  -> Dispatcher, UpstreamRegistry, SecretResolver
    "selfmcp_server.modules.notes",    # WS5  -> builtin ToolProvider
    # M4 content (ADR 0053): before mcp_front (prompts, resources, instructions)
    "selfmcp_server.modules.skills",   # WS-Content -> skills (prompts, get_skill)
    "selfmcp_server.modules.profile",  # WS-Content -> profile (self://profile)
    "selfmcp_server.modules.files",    # WS-Content -> files (/files/<id>, GC job)
    # after auth + devices (wraps token_verifier), before mcp_front (consumes it)
    "selfmcp_server.modules.approvals",  # WS-Approve -> approvals, panel_sessions, /i/*
    "selfmcp_server.modules.owner_bot",  # ADR 0102 -> owner_bot (Telegram approvals)
    "selfmcp_server.panel",            # WS-Panel -> /panel
    # after notes + panel (panel session, notes lock): /notes/*, /git/notes.git
    "selfmcp_server.modules.notes_web",  # WS-Content -> notes viewer, owner git remote
    "selfmcp_server.setup_api",        # WS-SetupAPI -> /setup/api/* (installer, ADR 0071)
    "selfmcp_server.ops.backup",       # WS-Backup -> `selfmcp backup ...` (M6, ADR 0078)
    "selfmcp_server.modules.telemetry",  # WS-Stats -> daily statistics via the relay (ADR 0075)
    "selfmcp_server.ops.update",       # WS-Updater -> maintenance guard, `selfmcp ops`
    # M7 (ADR 0088): spaces before the guest front, which consumes them
    "selfmcp_server.modules.spaces",   # WS-Spaces -> spaces, thread, provenance
    "selfmcp_server.guest_front",      # WS-GuestFront -> /s/<token>, guest login (WS-Auth)
    "selfmcp_server.mcp_front",        # WS1  -> /mcp (last: consumes everything)
)

ModuleSpec = str | Callable[["AppContext"], None]
Hook = Callable[[], Awaitable[None]]


class ModuleError(RuntimeError):
    pass


@dataclass
class Services:
    """Contract slots. Filled by modules via ``ctx.provide(name, impl)``."""

    catalog: CatalogStore | None = None
    tiering: TieringEngine | None = None
    dispatcher: Dispatcher | None = None
    upstreams: UpstreamRegistry | None = None
    calllog: CallLog | None = None
    events: EventBus | None = None
    secrets: SecretResolver | None = None
    outbox: Outbox | None = None
    profile: ProfileSource | None = None
    token_verifier: Any = None  # mcp TokenVerifier (WS2), consumed by mcp_front
    # ConnectService + ColdStartHintSource + instance providers (WS-C3, F6/F7/F12)
    connectors: ConnectService | None = None
    devices: DeviceRegistry | None = None  # WS-C5; CallContext.device snapshot (F8)
    # M3 (ADR 0040/0041): the human factor, the vaultd client, owner Inbox, session taint.
    approvals: Any = None  # contracts.approvals.ApprovalService
    vault: Any = None  # contracts.vault.VaultClient
    inbox: Any = None  # contracts.inbox.Inbox
    taint: Any = None  # contracts.inbox.TaintTracker
    panel_sessions: Any = None  # contracts.panel.PanelSessions
    # M4 (ADR 0050/0053): skills store and files store
    skills: Any = None  # contracts.skills.SkillStore
    files: Any = None  # contracts.files.FileStore
    # M6 (ADR 0076): ``ops.update.MaintenanceGuard``; the front refuses calls while on
    maintenance: Any = None
    # M7 (ADR 0088): contracts.spaces SpaceService / Thread / ProvenanceStore / LinkRegistry,
    # and the guest login + token service (``auth.guest.GuestAuth``)
    spaces: Any = None
    thread: Any = None
    provenance: Any = None
    link_registry: Any = None
    guest_auth: Any = None
    # ADR 0096: owner-configurable approvals (``modules.permissions.Permissions``)
    permissions: Any = None
    # ADR 0099: per-device / per-client MCP access (``modules.permissions.access``)
    access: Any = None
    # ADR 0102: the owner's own Telegram bot (``modules.owner_bot.OwnerBot``)
    owner_bot: Any = None
    # ADR 0105: the statistics screen (``modules.telemetry.TelemetryAdmin``)
    telemetry: Any = None
    builtin_providers: list[ToolProvider] = field(default_factory=list)
    # Live provider lists that change at run time (connector instances, F7); the gateway
    # reads them on every lookup.
    provider_sources: list[Callable[[], list[ToolProvider]]] = field(default_factory=list)

    def require(self, name: str) -> Any:
        value = getattr(self, name)
        if value is None:
            raise ModuleError(f"service '{name}' is not provided by any registered module")
        return value


SERVICE_NAMES = frozenset(f.name for f in fields(Services)) - {"builtin_providers",
                                                               "provider_sources"}


class AppContext:
    def __init__(self, settings: Settings, *, clock: Clock = system_clock) -> None:
        self.settings = settings
        self.clock = clock
        self.services = Services()
        self.registered: list[str] = []
        self.skipped: list[str] = []
        self.routers: list[tuple[APIRouter, str]] = []
        self.mounts: list[tuple[str, Any]] = []
        self.middlewares: list[tuple[Any, dict[str, Any]]] = []
        self.startup: list[Hook] = []
        self.shutdown: list[Hook] = []
        self.cli_groups: list[tuple[typer.Typer, str]] = []
        self.cli_commands: list[tuple[Callable[..., Any], str]] = []
        self._providers_by: dict[str, str] = {}
        self._engine: AsyncEngine | None = None
        self._sessions: async_sessionmaker[AsyncSession] | None = None
        self._jobs: procrastinate.App | None = None
        self._current: str = "<core>"
        # "app" (HTTP server) or "worker"; long-lived pollers that must run once per
        # install (connector event pump, hub) start only in the app (ADR 0032)
        self.process: str = "app"

    # ---- data access (lazy: nothing connects until first use)
    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = create_engine(self.settings)
        return self._engine

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        if self._sessions is None:
            self._sessions = session_factory(self.engine)
        return self._sessions

    @property
    def jobs(self) -> procrastinate.App:
        """Procrastinate app shared by web and worker. Jobs carry ids only (S22)."""
        if self._jobs is None:
            import procrastinate

            self._jobs = procrastinate.App(
                connector=procrastinate.PsycopgConnector(conninfo=self.settings.libpq_conninfo()))
        return self._jobs

    @property
    def jobs_used(self) -> bool:
        return self._jobs is not None

    # ---- registration API
    def provide(self, name: str, impl: Any, *, override: bool = False) -> None:
        if name not in SERVICE_NAMES:
            raise ModuleError(f"unknown service slot '{name}' (known: {sorted(SERVICE_NAMES)})")
        if getattr(self.services, name) is not None and not override:
            raise ModuleError(f"service '{name}' already provided by {self._providers_by[name]}")
        setattr(self.services, name, impl)
        self._providers_by[name] = self._current

    def add_builtin_provider(self, provider: ToolProvider) -> None:
        self.services.builtin_providers.append(provider)

    def add_provider_source(self, source: Callable[[], list[ToolProvider]]) -> None:
        self.services.provider_sources.append(source)

    def include_router(self, router: APIRouter, prefix: str = "") -> None:
        self.routers.append((router, prefix))

    def mount(self, path: str, app: Any) -> None:
        self.mounts.append((path, app))

    def add_middleware(self, cls: Any, **options: Any) -> None:
        self.middlewares.append((cls, options))

    def on_startup(self, fn: Hook) -> None:
        self.startup.append(fn)

    def on_shutdown(self, fn: Hook) -> None:
        self.shutdown.append(fn)

    def add_cli(self, app: typer.Typer, name: str) -> None:
        self.cli_groups.append((app, name))

    def add_cli_command(self, fn: Callable[..., Any], name: str) -> None:
        self.cli_commands.append((fn, name))

    # ---- module loading
    def register_modules(self, modules: Sequence[ModuleSpec]) -> None:
        for spec in modules:
            if callable(spec):
                self._run_register(getattr(spec, "__qualname__", repr(spec)), spec)
                continue
            if not _module_exists(spec):
                self.skipped.append(spec)
                continue
            mod = importlib.import_module(spec)
            fn = getattr(mod, "register", None)
            if not callable(fn):
                raise ModuleError(f"{spec} has no register(ctx) function")
            self._run_register(spec, fn)

    def _run_register(self, name: str, fn: Callable[[AppContext], None]) -> None:
        self._current = name
        try:
            fn(self)
        finally:
            self._current = "<core>"
        self.registered.append(name)

    def fill_defaults(self) -> None:
        """Event bus default; with ``use_fakes`` also every empty slot (never in prod)."""
        s = self.settings
        if s.use_fakes and s.env == "prod":
            raise ModuleError("SELFMCP_USE_FAKES is not allowed with SELFMCP_ENV=prod")
        if self.services.events is None:
            use_pg = not s.use_fakes and s.env != "test"
            self.services.events = (PgEventBus(s.libpq_conninfo()) if use_pg
                                    else LocalEventBus())
            self._providers_by["events"] = "<core>"
        if not s.use_fakes:
            return
        from selfmcp_core.testing.fakes import FakeServices

        fk = FakeServices.build()
        if isinstance(self.services.events, LocalEventBus):
            fk.catalog.events = self.services.events
        for name in ("catalog", "tiering", "dispatcher", "upstreams", "calllog", "secrets",
                     "outbox", "profile"):
            if getattr(self.services, name) is None:
                setattr(self.services, name, getattr(fk, name))
                self._providers_by[name] = "<fakes>"


def _module_exists(dotted: str) -> bool:
    try:
        return importlib.util.find_spec(dotted) is not None
    except ModuleNotFoundError:  # a parent package is missing
        return False


def build_context(settings: Settings | None = None, *,
                  modules: Sequence[ModuleSpec] | None = None,
                  services: dict[str, Any] | None = None) -> AppContext:
    """Create the context, apply ``services`` overrides, register modules, fill defaults."""
    settings = settings or get_settings()
    ctx = AppContext(settings)
    for name, impl in (services or {}).items():
        ctx._current = "<override>"
        ctx.provide(name, impl)
    ctx._current = "<core>"
    if modules is None:
        modules = list(settings.modules) or list(DEFAULT_MODULES)
    ctx.register_modules(modules)
    ctx.fill_defaults()
    return ctx


def create_app(settings: Settings | None = None, *,
               modules: Sequence[ModuleSpec] | None = None,
               services: dict[str, Any] | None = None) -> FastAPI:
    """ASGI app factory (``uvicorn --factory selfmcp_server.app:create_app``)."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    ctx = build_context(settings, modules=modules, services=services)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        bus = ctx.services.events
        if isinstance(bus, PgEventBus):
            await bus.start()
        if ctx.jobs_used:
            await ctx.jobs.open_async()
        for hook in ctx.startup:
            await hook()
        log.info("selfmcp started", extra={"fields": {"version": __version__,
                                                      "count": len(ctx.registered)}})
        try:
            yield
        finally:
            for hook in reversed(ctx.shutdown):
                await hook()
            if ctx.jobs_used:
                await ctx.jobs.close_async()
            if isinstance(bus, PgEventBus):
                await bus.stop()
            if ctx._engine is not None:
                await ctx._engine.dispose()

    app = FastAPI(title="SelfMCP", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        try:
            async with ctx.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "db_unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/_cloud/usage", include_in_schema=False)
    async def cloud_usage(request: Request) -> JSONResponse:
        """Counts for the SelfMCP Cloud console (ADR 0104): no names, no content. Only
        with ``SELFMCP_CLOUD_USAGE_TOKEN`` set (a hosted tester's stack); the front proxy
        does not route this path, the host reads it inside the container."""
        import hmac
        import os

        want = os.environ.get("SELFMCP_CLOUD_USAGE_TOKEN", "")
        got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if len(want) < 32 or not hmac.compare_digest(want, got):
            return JSONResponse({"error": "not found"}, status_code=404)
        out: dict[str, object] = {"version": __version__}
        try:
            async with ctx.engine.connect() as conn:
                out["mcps"] = (await conn.execute(text(
                    "SELECT count(*) FROM upstream WHERE kind <> 'builtin' "
                    "AND state <> 'removed'"))).scalar_one()
                row = (await conn.execute(text(
                    "SELECT count(*) FILTER (WHERE ts >= now() - interval '24 hours'), "
                    "count(*) FILTER (WHERE ts >= now() - interval '10 minutes'), max(ts) "
                    "FROM tool_call WHERE ts >= now() - interval '30 days' "
                    "AND eval_run_id IS NULL"))).one()
                out["calls_24h"], out["calls_10m"] = int(row[0]), int(row[1])
                out["last_call_at"] = row[2].isoformat() if row[2] else None
                out["owner"] = (await conn.execute(text(
                    "SELECT count(*) FROM owner"))).scalar_one() > 0
        except Exception as exc:  # the console shows "unknown", never a stack trace
            out["error"] = type(exc).__name__
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    for router, prefix in ctx.routers:
        app.include_router(router, prefix=prefix)
    for path, sub in ctx.mounts:
        app.mount(path, sub)
    for cls, options in ctx.middlewares:
        app.add_middleware(cls, **options)
    return app
