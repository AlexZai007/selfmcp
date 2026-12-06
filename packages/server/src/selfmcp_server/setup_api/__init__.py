"""WS-SetupAPI (ADR 0071): the server side of the installer, ``/setup/api/*``.

``register(ctx)`` mounts the routes and keeps one ``SetupService`` per app context;
``selfmcp admin setup-token`` (auth CLI) issues the owner-setup token through
``SetupTokens``.
"""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING

from selfmcp_server.setup_api.routes import build_router
from selfmcp_server.setup_api.service import Deps, SetupError, SetupService
from selfmcp_server.setup_api.sessions import InstallerSessions
from selfmcp_server.setup_api.store import SetupStore
from selfmcp_server.setup_api.tokens import SetupTokens

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["Deps", "SetupError", "SetupService", "SetupStore", "SetupTokens", "get_service",
           "register"]

_services: weakref.WeakKeyDictionary[AppContext, SetupService] = weakref.WeakKeyDictionary()


def get_service(ctx: AppContext) -> SetupService:
    return _services[ctx]


def register(ctx: AppContext) -> None:
    svc = SetupService(Deps(ctx=ctx), tokens=SetupTokens(ctx.settings.secrets_dir,
                                                         clock=ctx.clock),
                       store=SetupStore(ctx.settings.data_dir / "setup"),
                       sessions=InstallerSessions(ctx.clock), clock=ctx.clock)
    _services[ctx] = svc
    ctx.include_router(build_router(svc))
    from selfmcp_server.setup_api.passkey_page import build_page_router

    ctx.include_router(build_page_router(svc))
