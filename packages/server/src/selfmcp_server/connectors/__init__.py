"""WS-C3 connector lifecycle in the server (ARCH §4; ADR 0017, 0020, 0024).

``register(ctx)`` (after ``selfmcp_server.auth``) builds one ``ConnectorModule``: registry
(``ConnectorRegistry``), setup driver + page ``/c/<instance>/setup``, event collector
(``ConnectorEvents``) with notification rules, bridge gateway, review backend, the builtin
``events_recent`` provider and the ``selfmcp connector`` CLI.
"""

from __future__ import annotations

import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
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
           "make_register", "register"]

_modules: weakref.WeakKeyDictionary[AppContext, ConnectorModule] = weakref.WeakKeyDictionary()


def get_module(ctx: AppContext) -> ConnectorModule:
    return _modules[ctx]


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

        def make(stores: tuple[Any, Any]) -> ConnectorModule:
            kw: dict[str, Any] = {
                "derive_trust": real_derive_trust(cfg.release_digests_file),
                "drafts": FileDraftStore(cfg.drafts_dir or data / "drafts"),
                "infer": real_infer(), "parse_manifest": real_parse_manifest(),
                "service_budget_mb": cfg.service_budget_mb,
                "server_hosts": tuple(h for h in [urlsplit(ctx.settings.public_url).hostname]
                                      if h),
                "clock": ctx.clock, **overrides}
            return build_module(store=stores[0], event_store=stores[1], cipher=key,
                                signer=key, secrets_file=cfg.secrets_file or
                                data / "secrets.bin", base_url=ctx.settings.public_url, **kw)

        mod = make(memory_stores() if use_memory else sql_stores(lambda: ctx.engine, key))
        _modules[ctx] = mod
        from selfmcp_server.connectors.front import ConnectorFront

        ctx.provide("connectors", ConnectorFront(mod))
        ctx.add_builtin_provider(mod.events_provider)
        ctx.include_router(build_router(mod.setup, verifier=verifier, signer=key,
                                        public_url=ctx.settings.public_url))
        ctx.on_startup(_start(mod))
        ctx.on_shutdown(mod.bridge.stop)

        @asynccontextmanager
        async def source() -> AsyncIterator[ConnectorModule]:
            if use_memory:
                yield mod
                return
            from selfmcp_core.db.engine import create_engine

            engine = create_engine(ctx.settings)
            try:
                yield make(sql_stores(lambda: engine, key))
            finally:
                await engine.dispose()

        src: Callable[[], AbstractAsyncContextManager[ConnectorModule]] = source
        ctx.add_cli(build_connector_cli(src), "connector")

    return _register


def _start(mod: ConnectorModule) -> Callable[[], Any]:
    async def go() -> None:
        mod.bridge.start()
    return go


register = make_register()
