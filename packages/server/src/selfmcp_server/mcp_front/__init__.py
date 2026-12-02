"""WS1 MCP front: dual-era MCP endpoint at ``/mcp`` (ARCH §3)."""

from __future__ import annotations

import uuid
import weakref
from typing import TYPE_CHECKING

from fastapi import APIRouter

from selfmcp_core import __version__
from selfmcp_core.contracts import Principal
from selfmcp_server.mcp_front.sdk_adapter import PRINCIPAL_CLAIM, PrincipalUser, SdkFront
from selfmcp_server.mcp_front.server import EventFanout, FrontServer
from selfmcp_server.mcp_front.settings import FrontSettings

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["PRINCIPAL_CLAIM", "FrontServer", "FrontSettings", "PrincipalUser", "SdkFront",
           "front_of", "register"]

_INSTANCES: weakref.WeakKeyDictionary[AppContext, SdkFront] = weakref.WeakKeyDictionary()


def front_of(ctx: AppContext) -> SdkFront:
    return _INSTANCES[ctx]


def register(ctx: AppContext) -> None:
    fs = FrontSettings()
    front = FrontServer(lambda: ctx.services, server_version=__version__)

    def anonymous() -> Principal | None:
        if not fs.allow_anonymous or ctx.settings.env == "prod":
            return None
        return Principal(connection_id=uuid.UUID(int=0), client_family="other",
                         client_label="anonymous-dev", mode=fs.anonymous_mode,
                         scopes=frozenset({"mcp"}), token_kind="static")  # noqa: S106

    sdk = SdkFront(front, version=__version__, public_url=ctx.settings.public_url,
                   verifier=lambda: ctx.services.token_verifier, anonymous=anonymous,
                   allowed_hosts=fs.allowed_hosts, allowed_origins=fs.allowed_origins,
                   dns_rebinding_protection=fs.dns_rebinding_protection,
                   check_token_resource=fs.check_token_resource,
                   session_idle_timeout=fs.session_idle_timeout_s)
    _INSTANCES[ctx] = sdk
    router = APIRouter()
    router.add_route(fs.path, sdk.asgi(), include_in_schema=False)  # type: ignore[arg-type]
    ctx.include_router(router)
    fanout = EventFanout(lambda: ctx.services.events, sdk.notify_tools_changed,
                         sdk.notify_prompts_changed)
    ctx.on_startup(sdk.start)
    ctx.on_startup(fanout.start)
    ctx.on_shutdown(fanout.stop)
    ctx.on_shutdown(sdk.stop)
