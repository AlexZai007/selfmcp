"""WS-Panel: the owner panel under ``/panel`` (ARCH §1.1, §5.4, §7; PLAN M3).

Jinja2 + HTMX, English only, every string in ``strings/en.toml`` behind ``t()``. Screens:
Home, Inbox, Connect -> Review, Setup, Activity, Devices, Advanced (connections,
analytics, settings), plus the Web Push notify sink. ``register(ctx)`` wires whatever the
app context offers; ``build_panel(PanelDeps(...))`` builds it from explicit dependencies.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from selfmcp_server.panel.core import Panel
from selfmcp_server.panel.deps import PanelDeps, PanelSettings
from selfmcp_server.panel.i18n import Strings, load_strings
from selfmcp_server.panel.routes import build

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["Panel", "PanelDeps", "PanelSettings", "Strings", "build_panel", "get_panel",
           "load_strings", "make_register", "register"]

log = logging.getLogger(__name__)
_panels: weakref.WeakKeyDictionary[AppContext, Panel] = weakref.WeakKeyDictionary()


def build_panel(deps: PanelDeps, *, strings: Strings | None = None) -> Panel:
    panel = Panel(deps, strings=strings)
    build(panel)
    return panel


def get_panel(ctx: AppContext) -> Panel:
    return _panels[ctx]


def _slot(ctx: AppContext, name: str) -> Any:
    return getattr(ctx.services, name, None)


def _push(ctx: AppContext, cfg: PanelSettings, key: Any) -> Any:
    from selfmcp_server.panel.push import MemoryPushStore, PushService, SqlPushStore, Vapid

    try:
        vapid = Vapid.load_or_create(ctx.settings.data_dir / "panel" / "vapid.bin", key)
    except Exception as exc:  # no writable data dir: the panel works without push
        log.warning("web push disabled", extra={"fields": {
            "event": "panel_push_disabled", "module": "panel", "error": type(exc).__name__}})
        return None
    store: Any = MemoryPushStore() if ctx.settings.use_fakes \
        else SqlPushStore(lambda: ctx.sessions)
    return PushService(store, key, vapid, subject=ctx.settings.public_url, clock=ctx.clock,
                       extra_hosts=cfg.push_hosts.split(","))


def _from_modules(ctx: AppContext, d: PanelDeps) -> None:
    """Sibling M3 modules that keep their objects on a module record, not in a slot."""
    if d.approvals is None or d.sessions is None or d.passkeys is None:
        try:
            from selfmcp_server.modules.approvals import get_module as approvals_of

            mod = approvals_of(ctx)
            d.approvals = d.approvals or mod.service
            d.sessions = d.sessions or mod.sessions
            d.passkeys = d.passkeys or getattr(mod, "passkeys", None)
        except (KeyError, ImportError, AttributeError):
            pass
    if d.vault is None:
        try:
            from selfmcp_server.modules.vault import get as vault_of

            vault = vault_of(ctx)
            d.vault = vault.client if vault is not None else None
            if d.vault_awake is None and vault is not None:
                d.vault_awake = vault.awake
        except (ImportError, AttributeError):
            pass
    if d.taint is None:
        tracker = getattr(getattr(ctx.services.dispatcher, "deps", None), "taint", None)
        d.taint = tracker() if callable(tracker) else None


def fill_deps(ctx: AppContext, d: PanelDeps) -> PanelDeps:
    """Fill every dependency that is still empty from the app context. Called at
    registration and again at startup, so modules registered after the panel count too."""
    from selfmcp_server.panel import adapters

    auth: Any = None
    try:
        from selfmcp_server.auth import get_service

        auth = get_service(ctx)
    except (KeyError, ImportError):
        auth = None
    for name in ("sessions", "approvals", "vault", "inbox", "taint", "outbox", "devices",
                 "permissions", "access", "skills", "owner_bot"):
        if getattr(d, name) is None:
            slot = {"sessions": "panel_sessions"}.get(name, name)
            setattr(d, name, _slot(ctx, slot))
    _from_modules(ctx, d)
    if auth is not None:
        d.login = d.login or adapters.AuthOwnerLogin(auth)
        d.connections = d.connections or adapters.AuthConnections(auth)
        if d.owner_totp is None:
            d.owner_totp = adapters.owner_totp_secret(auth)
    if d.connectors is None:
        try:
            from selfmcp_server.connectors import get_module

            d.connectors = get_module(ctx)
        except (KeyError, ImportError):
            pass
    if d.questions is None and "selfmcp_server.gateway" in ctx.registered:
        from selfmcp_server.gateway.elicit_relay import get_relay

        d.questions = get_relay(ctx)
    if d.activity is None:
        calllog = _slot(ctx, "calllog")
        if hasattr(calllog, "records"):
            d.activity = adapters.MemoryActivity(calllog)
        elif not ctx.settings.use_fakes:
            d.activity = adapters.SqlActivity(lambda: ctx.engine)
    if d.local_entries is None:
        from selfmcp_server.devices.local_entries import LocalEntryStore

        d.local_entries = LocalEntryStore.for_data_dir(ctx.settings.data_dir)
    if d.catalog_store is None:
        d.catalog_store = _slot(ctx, "catalog")
    spaces_mod = _slot(ctx, "spaces")  # M7: WS-Spaces' SpacesModule
    if d.spaces is None and getattr(spaces_mod, "service", None) is not None:
        from selfmcp_server.panel.routes.share import ModuleAdmin

        d.spaces = ModuleAdmin(spaces_mod)
    if d.provenance is None:
        d.provenance = getattr(spaces_mod, "provenance", None)
    if d.upstreams is None:
        d.upstreams = _slot(ctx, "upstreams")
    if d.telemetry is None:
        d.telemetry = _slot(ctx, "telemetry")
    if d.effects_review is None and d.catalog_store is not None and not ctx.settings.use_fakes:
        from selfmcp_server.catalog.effects import PgEffectsReview

        d.effects_review = PgEffectsReview(lambda: ctx.sessions, approvals=d.approvals,
                                           inbox=d.inbox, catalog=d.catalog_store,
                                           clock=ctx.clock)
    if d.updates is None:
        try:
            from selfmcp_server.ops.update.panel import source_for

            d.updates = source_for(ctx)
        except ImportError:
            pass
    if d.backups is None:
        from selfmcp_server.ops.backup.panel import source_for as backups_for

        d.backups = backups_for(ctx)
    if d.catalog is None:
        cat_dir = d.settings.catalog_dir
        if cat_dir is None:
            from selfmcp_server.catalog.curated import default_root

            cat_dir = default_root() / "connectors"  # the shipped curated entries (M4)
        if cat_dir.is_dir():
            d.catalog = adapters.FileCatalog(cat_dir)
    if d.market is None:
        d.market = _market(ctx, d)
    if d.push is None and d.settings.push:
        from selfmcp_server.auth.crypto import ServerKey

        key = auth.key if auth is not None else ServerKey(
            ctx.settings.secrets_dir / "server.key")
        d.push = _push(ctx, d.settings, key)
    if d.push is not None and d.connectors is not None and d.connectors.notify is not None:
        from selfmcp_server.panel.push import attach

        attach(d.connectors.notify, d.push)
    return d


def _market(ctx: AppContext, d: PanelDeps) -> Any:
    """The marketplace (ADR 0101): a snapshot in the ``settings`` table, imported by the
    app over public HTTPS (``SELFMCP_MARKET=0`` turns the import off; the page then shows
    the curated catalog and the last snapshot, if any)."""
    import os

    from selfmcp_server.panel.market import Market, MemoryMarketStore, PgMarketStore

    async def curated() -> list[Any]:
        return list(await d.catalog.entries()) if d.catalog is not None else []

    store: Any = MemoryMarketStore() if ctx.settings.use_fakes else PgMarketStore(
        lambda: ctx.engine)
    get = None
    if os.environ.get("SELFMCP_MARKET", "1") != "0" and not ctx.settings.use_fakes \
            and ctx.settings.env != "test":
        import httpx

        from selfmcp_server.panel.market import http_get

        get = http_get(httpx.AsyncClient(),
                       github_token=os.environ.get("SELFMCP_MARKET_GITHUB_TOKEN") or None)
    return Market(store, get=get, curated=curated, clock=ctx.clock.now)


def _market_loop(ctx: AppContext, d: PanelDeps) -> None:
    """Hourly check; the import itself runs when the snapshot is a day old (one process
    at a time: a Postgres advisory lock)."""
    import asyncio
    import contextlib

    tasks: list[asyncio.Task[None]] = []

    async def tick() -> None:
        m = d.market
        if m is None or m.get is None or not await m.due():
            return
        from sqlalchemy import text

        async with ctx.engine.connect() as conn:
            got = (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                      {"k": 0x5E1F_0101})).scalar()
            if not got:
                return
            try:
                await m.refresh()
            finally:
                await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": 0x5E1F_0101})

    async def loop() -> None:
        await asyncio.sleep(60)  # let the app settle after a start or an update
        while True:
            try:
                await tick()
            except Exception:
                log.warning("marketplace: import failed", exc_info=True)
            await asyncio.sleep(3600)

    async def startup() -> None:
        tasks.append(asyncio.get_running_loop().create_task(loop()))

    async def shutdown() -> None:
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t

    ctx.on_startup(startup)
    ctx.on_shutdown(shutdown)


def make_register(*, deps: PanelDeps | None = None, settings: PanelSettings | None = None,
                  ) -> Callable[[AppContext], None]:
    def _register(ctx: AppContext) -> None:
        cfg = settings or (deps.settings if deps is not None else PanelSettings())
        if not cfg.enabled:
            return
        d = deps or PanelDeps(public_url=ctx.settings.public_url, clock=ctx.clock,
                              settings=cfg)
        fill_deps(ctx, d)
        panel = build_panel(d)
        _panels[ctx] = panel
        ctx.include_router(panel.router)

        async def late() -> None:
            fill_deps(ctx, d)

        ctx.on_startup(late)
        if not ctx.settings.use_fakes and ctx.settings.env != "test":
            _market_loop(ctx, d)

    return _register


register = make_register()
