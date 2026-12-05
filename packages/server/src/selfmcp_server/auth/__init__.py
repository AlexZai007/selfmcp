"""WS2 Auth: static tokens, token verifier, OAuth 2.1 authorization server (ARCH §5).

Provides the ``token_verifier`` slot (``SelfTokenVerifier``), routes under ``/oauth/*``
and ``/.well-known/*``, the Origin/Sec-Fetch-Site guard, and the ``selfmcp token`` /
``selfmcp admin`` CLI groups.
"""

from __future__ import annotations

import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING

from selfmcp_core.clock import Clock
from selfmcp_server.auth.cimd import CimdFetcher
from selfmcp_server.auth.cli import build_admin_cli, build_token_cli
from selfmcp_server.auth.clientip import ClientIpMiddleware, current_client_ip, parse_networks
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.auth.guard import OriginGuardMiddleware
from selfmcp_server.auth.routes import build_router
from selfmcp_server.auth.scopes import allows, principal_allows
from selfmcp_server.auth.service import AuthService
from selfmcp_server.auth.store import AuthStore, MemoryAuthStore
from selfmcp_server.auth.store_sql import SqlAuthStore
from selfmcp_server.auth.verifier import (
    SelfTokenVerifier,
    principal_from_token,
    protect,
    sdk_auth_settings,
)

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["AuthConfig", "AuthService", "SelfTokenVerifier", "allows", "current_client_ip",
           "get_service", "make_register", "principal_allows", "principal_from_token",
           "protect", "register", "sdk_auth_settings"]

_services: weakref.WeakKeyDictionary[AppContext, AuthService] = weakref.WeakKeyDictionary()


def get_service(ctx: AppContext) -> AuthService:
    """The auth service registered on ``ctx`` (for other modules and tests)."""
    return _services[ctx]


def make_register(*, config: AuthConfig | None = None, store: AuthStore | None = None,
                  fetcher: CimdFetcher | None = None,
                  clock: Clock | None = None) -> Callable[[AppContext], None]:
    """A ``register`` with explicit dependencies (tests: ``create_app(modules=[...])``)."""

    def _register(ctx: AppContext) -> None:
        cfg = config or AuthConfig()
        kind = cfg.store
        if kind == "auto":
            kind = "memory" if ctx.settings.use_fakes else "sql"
        if kind == "memory" and ctx.settings.env == "prod" and store is None:
            raise RuntimeError("SELFMCP_AUTH_STORE=memory is not allowed in prod")
        the_store: AuthStore = store or (MemoryAuthStore() if kind == "memory"
                                         else SqlAuthStore(lambda: ctx.sessions))
        svc = AuthService(ctx.settings, cfg, the_store, clock or ctx.clock, fetcher=fetcher)
        svc.access = ctx.services.access  # ADR 0099 (permissions registers first)
        _services[ctx] = svc
        ctx.provide("token_verifier", SelfTokenVerifier(svc))
        ctx.include_router(build_router(svc))
        ctx.add_middleware(OriginGuardMiddleware, public_url=ctx.settings.public_url)
        ctx.add_middleware(ClientIpMiddleware, trusted=parse_networks(cfg.trusted_proxies))

        def source() -> AbstractAsyncContextManager[AuthService]:
            return _cli_service(ctx, cfg, svc, sql=isinstance(the_store, SqlAuthStore))

        ctx.add_cli(build_token_cli(source), "token")
        ctx.add_cli(build_admin_cli(source), "admin")

    return _register


@asynccontextmanager
async def _cli_service(ctx: AppContext, cfg: AuthConfig, svc: AuthService, *,
                       sql: bool) -> AsyncIterator[AuthService]:
    """CLI commands run in a fresh event loop each, so they get a fresh engine."""
    if not sql:
        yield svc
        return
    from selfmcp_core.db.engine import create_engine, session_factory

    engine = create_engine(ctx.settings)
    sessions = session_factory(engine)
    try:
        yield AuthService(ctx.settings, cfg, SqlAuthStore(lambda: sessions), svc.clock,
                          fetcher=svc.clients.fetcher)
    finally:
        await engine.dispose()


register = make_register()
