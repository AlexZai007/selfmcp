"""WS-C3 connector lifecycle in the server (ARCH §4; ADR 0017, 0020, 0024).

``register(ctx)`` (after ``selfmcp_server.auth``) builds one ``ConnectorModule``: registry
(``ConnectorRegistry``), setup driver + page ``/c/<instance>/setup``, event collector
(``ConnectorEvents``) with notification rules, bridge gateway, review backend, the builtin
``events_recent`` provider and the ``selfmcp connector`` CLI.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from selfmcp_server.connectors.cli import build_connector_cli
from selfmcp_server.connectors.module import (
    ConnectorModule,
    ConnectorsSettings,
    build_module,
    memory_stores,
    real_derive_trust,
    real_infer,
    real_parse_manifest,
    sql_stores,
)
from selfmcp_server.connectors.review import FileDraftStore

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["ConnectorModule", "ConnectorsSettings", "build_module", "get_module",
           "make_register", "module_source", "register"]

_modules: weakref.WeakKeyDictionary[AppContext, ConnectorModule] = weakref.WeakKeyDictionary()


_sources: weakref.WeakKeyDictionary[
    AppContext, Callable[[], AbstractAsyncContextManager[ConnectorModule]]] = \
    weakref.WeakKeyDictionary()


def get_module(ctx: AppContext) -> ConnectorModule:
    return _modules[ctx]


def module_source(ctx: AppContext) -> Callable[[], AbstractAsyncContextManager[ConnectorModule]]:
    """The module a CLI command works with (own DB engine per run); KeyError when the
    connectors module is not registered."""
    return _sources[ctx]


class _AuthOwnerVerifier:
    def __init__(self, svc: Any) -> None:
        self.svc = svc

    def throttled(self, ip: str) -> float:
        lim = self.svc.limits
        wait = max(lim.lockout.retry_after(ip), lim.login.retry_after(ip))
        if wait > 0:
            return float(wait)
        return 0.0 if lim.login.hit(ip) else 1.0

    async def verify(self, password: str, totp: str, *, ip: str) -> bool:
        lim = self.svc.limits
        owner = await self.svc.store.get_owner()
        async with lim.login_slots:
            pw_ok = await self.svc.owner.verify_password(owner, password)
        ok = bool(pw_ok and owner is not None
                  and await self.svc.owner.verify_totp(owner, totp))
        if ok:
            lim.lockout.success(ip)
        else:
            lim.lockout.failure(ip)
        await self.svc.store.log_event("login", ok=ok, ip=ip, detail="connector setup page")
        return ok


def _migrate_secrets(mod: ConnectorModule) -> Callable[[], Awaitable[None]]:
    async def run() -> None:
        from selfmcp_server.connectors.vault_store import migrate_file_store

        assert mod.file_secrets is not None
        try:
            await migrate_file_store(mod.file_secrets, mod.secrets)
        except Exception as exc:  # vaultd not up yet: the file stays, next start retries
            logging.getLogger(__name__).warning(
                "connector secrets not moved into vaultd yet",
                extra={"fields": {"error": type(exc).__name__}})

    return run


def make_register(*, settings: ConnectorsSettings | None = None,
                  **overrides: Any) -> Callable[[AppContext], None]:
    def _register(ctx: AppContext) -> None:
        from selfmcp_server.auth import get_service
        from selfmcp_server.auth.crypto import ServerKey
        from selfmcp_server.connectors.routes import build_router

        cfg = settings or ConnectorsSettings()
        try:
            auth = get_service(ctx)
            key = auth.key
            verifier: Any = _AuthOwnerVerifier(auth)
        except KeyError:
            key, verifier = ServerKey(ctx.settings.secrets_dir / "server.key"), None
        data = ctx.settings.data_dir / "connectors"
        use_memory = cfg.store == "memory" or (cfg.store == "auto" and ctx.settings.use_fakes)

        def runner_kw() -> dict[str, Any]:
            if not cfg.orchestrator_url:
                return {}
            from selfmcp_orchestrator.bridge_client import BridgeClient
            from selfmcp_orchestrator.client import OrchestratorClient

            # the event pump long-polls every runner's socket: one httpx INFO line per poll
            # per instance would flood the server log
            logging.getLogger("httpx").setLevel(logging.WARNING)
            return {"runner_api": OrchestratorClient(cfg.orchestrator_url,
                                                     cfg.orchestrator_token),
                    "bridge_client": BridgeClient(str(cfg.bridge_sockets_dir)),
                    "artifacts_file": cfg.artifacts_file or data / "artifacts.json"}

        def make(stores: tuple[Any, Any]) -> ConnectorModule:
            kw: dict[str, Any] = {
                "derive_trust": real_derive_trust(cfg.release_digests_file),
                "drafts": FileDraftStore(cfg.drafts_dir or data / "drafts"),
                "infer": real_infer(), "parse_manifest": real_parse_manifest(),
                "service_budget_mb": cfg.service_budget_mb,
                "server_hosts": tuple(h for h in [urlsplit(ctx.settings.public_url).hostname]
                                      if h),
                "clock": ctx.clock, "sources_dir": cfg.sources_dir or data / "sources",
                "hub_interval_s": cfg.hub_interval_s,
                # the vaultd client (modules.vault registers first): connector secrets
                # live there once it is on; without it the M2a file store stays (ADR 0049)
                "vault": ctx.services.vault,
                # no orchestrator = package sources are refused up front (ADR 0095); fakes
                # mode (tests, dev) keeps installing them without a runner
                "runtime_required": not ctx.settings.use_fakes, **runner_kw(), **overrides}
            return build_module(store=stores[0], event_store=stores[1], cipher=key,
                                signer=key, secrets_file=cfg.secrets_file or
                                data / "secrets.bin", base_url=ctx.settings.public_url, **kw)

        mod = make(memory_stores() if use_memory else sql_stores(lambda: ctx.engine, key))
        _modules[ctx] = mod
        mod.permissions = ctx.services.permissions  # ADR 0096 (None without the module)
        if mod.review is not None and not ctx.settings.use_fakes:
            from selfmcp_server.connectors.pkgmeta import RegistryLookup

            mod.review.lookup = RegistryLookup()  # pins `npx pkg` without a version
        from selfmcp_server.connectors.front import ConnectorFront

        ctx.provide("connectors", ConnectorFront(mod))
        ctx.add_builtin_provider(mod.events_provider)
        if mod.hub is not None:
            hub = mod.hub
            ctx.add_provider_source(hub.providers)

            async def sync(uid: str) -> Any:
                ups = ctx.services.upstreams
                fn = getattr(ups, "sync", None)
                return await fn(uid) if fn is not None else None

            hub.sync = sync

            def relay() -> Any:
                from selfmcp_server.gateway.elicit_relay import get_relay

                return get_relay(ctx)

            hub.relay = relay
            ctx.on_startup(_start_hub(hub, ctx))
            ctx.on_shutdown(hub.stop)
        if mod.runner is not None:
            ctx.on_shutdown(_close_runner(mod))
        ctx.include_router(build_router(mod.setup, verifier=verifier, signer=key,
                                        public_url=ctx.settings.public_url))
        ctx.on_startup(_start(mod, ctx))
        ctx.on_shutdown(mod.bridge.stop)
        if mod.file_secrets is not None and mod.secrets is not mod.file_secrets \
                and ctx.process == "app":
            ctx.on_startup(_migrate_secrets(mod))

        @asynccontextmanager
        async def source() -> AsyncIterator[ConnectorModule]:
            if use_memory:
                yield mod
                return
            from selfmcp_core.db.engine import create_engine

            engine = create_engine(ctx.settings)
            cli_mod = make(sql_stores(lambda: engine, key))
            try:
                yield cli_mod
            finally:
                close = getattr(cli_mod.runner.api if cli_mod.runner else None, "aclose", None)
                if close is not None:
                    await close()
                await engine.dispose()

        src: Callable[[], AbstractAsyncContextManager[ConnectorModule]] = source
        _sources[ctx] = src
        ctx.add_cli(build_connector_cli(src), "connector")

    return _register


def _start_hub(hub: Any, ctx: AppContext) -> Callable[[], Any]:
    async def go() -> None:
        if ctx.process == "app":  # one consumer per install, not app + worker
            hub.start()
    return go


def _close_runner(mod: ConnectorModule) -> Callable[[], Any]:
    async def go() -> None:
        if mod.runner is not None:
            await mod.runner.aclose()  # the bridge stream readers (ADR 0044)
        close = getattr(mod.runner.api if mod.runner else None, "aclose", None)
        if close is not None:
            await close()
    return go


def _start(mod: ConnectorModule, ctx: AppContext) -> Callable[[], Any]:
    async def go() -> None:
        if ctx.process == "app":  # events are pumped (and rules fired) exactly once
            mod.bridge.start()
            review = getattr(mod, "review", None)
            if review is not None:
                with suppress(Exception):  # a cleanup never blocks the start
                    await review.purge_unusable()
    return go


register = make_register()
