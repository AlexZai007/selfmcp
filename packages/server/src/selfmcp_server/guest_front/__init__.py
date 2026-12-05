"""WS-GuestFront: the ``/s/<token>`` guest MCP endpoint and its sign-in (ARCH §15A; ADR 0088,
ADR 0089). Fills ``guest_auth`` and ``link_registry`` when no other module did; with
``SELFMCP_USE_FAKES=1`` (never in prod) also in-memory spaces, thread and provenance."""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter
from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core import __version__
from selfmcp_server.auth.guest import (
    GuestAuth,
    GuestMailSettings,
    GuestStore,
    MemoryGuestStore,
    SmtpLoginMailer,
    SqlGuestStore,
)
from selfmcp_server.guest_front.deps import M7Deps
from selfmcp_server.guest_front.gate import ASM_PREFIX, OIDC_PREFIX, PRM_PREFIX, GuestGate
from selfmcp_server.guest_front.quota import InProcessLinkRegistry, QuotaBook
from selfmcp_server.guest_front.sdk import GuestSdk
from selfmcp_server.guest_front.server import GuestFrontServer, GuestRequest

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["GuestFrontServer", "GuestGate", "GuestRequest", "GuestSdk", "Parts", "parts_of",
           "register"]


class GuestFrontSettings(BaseSettings):
    """``SELFMCP_GUEST_STORE``: where guest rows, sign-in flows and guest tokens live."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_GUEST_", extra="ignore",
                                      frozen=True)

    store: Literal["auto", "postgres", "memory"] = "auto"


class Parts:
    def __init__(self, front: GuestFrontServer, sdk: GuestSdk, gate: GuestGate) -> None:
        self.front, self.sdk, self.gate = front, sdk, gate


_PARTS: weakref.WeakKeyDictionary[AppContext, Parts] = weakref.WeakKeyDictionary()


def parts_of(ctx: AppContext) -> Parts:
    return _PARTS[ctx]


def _log_key(ctx: AppContext) -> bytes:
    from selfmcp_server.auth.crypto import ServerKey

    key = ServerKey(ctx.settings.secrets_dir / "server.key")
    return key._derive(b"selfmcp/guest-log/v1")


def register(ctx: AppContext) -> None:
    from selfmcp_server.auth.crypto import ServerKey
    from selfmcp_server.mcp_front.settings import FrontSettings

    s = ctx.settings
    svc = ctx.services
    if svc.link_registry is None:
        ctx.provide("link_registry", InProcessLinkRegistry())
    if s.use_fakes:
        if s.env == "prod":
            raise RuntimeError("SELFMCP_USE_FAKES is not allowed with SELFMCP_ENV=prod")
        _fill_fakes(ctx)
    if svc.guest_auth is None:
        kind = GuestFrontSettings().store
        memory = kind == "memory" or (kind == "auto" and s.use_fakes)
        if memory and s.env == "prod":
            raise RuntimeError("SELFMCP_GUEST_STORE=memory is refused in prod")
        store: GuestStore = (MemoryGuestStore() if memory
                             else SqlGuestStore(lambda: ctx.sessions))
        key = ServerKey(s.secrets_dir / "server.key")
        mail = GuestMailSettings()
        m7 = M7Deps(lambda: ctx.services)
        ctx.provide("guest_auth", GuestAuth(
            store, key=key, log_key=lambda: _log_key(ctx), mailer=SmtpLoginMailer(mail),
            clock=ctx.clock, https=s.public_url.startswith("https://"),
            anonymous_id=m7.anonymous_guest_id, on_verified=m7.note_verified))

    fs = FrontSettings()
    front = GuestFrontServer(lambda: ctx.services, public_url=s.public_url,
                             quotas=QuotaBook())
    sdk = GuestSdk(front, version=__version__, public_url=s.public_url,
                   allowed_hosts=fs.allowed_hosts, allowed_origins=fs.allowed_origins,
                   dns_rebinding_protection=fs.dns_rebinding_protection,
                   session_idle_timeout=fs.session_idle_timeout_s)
    gate = GuestGate(lambda: ctx.services, sdk.asgi(), public_url=s.public_url)
    _PARTS[ctx] = Parts(front, sdk, gate)
    router = APIRouter()
    for path in ("/s/{rest:path}", PRM_PREFIX + "/s/{rest:path}",
                 ASM_PREFIX + "/s/{rest:path}", OIDC_PREFIX + "/s/{rest:path}"):
        router.add_route(path, gate, include_in_schema=False)  # type: ignore[arg-type]
    ctx.include_router(router)
    ctx.on_startup(sdk.start)
    ctx.on_shutdown(sdk.stop)


def _fill_fakes(ctx: AppContext) -> None:
    from selfmcp_core.testing.m7_fakes import FakeProvenanceStore, FakeSpaceService, FakeThread

    svc = ctx.services
    if svc.spaces is None:
        ctx.provide("spaces", FakeSpaceService(registry=svc.link_registry))
    if svc.thread is None:
        ctx.provide("thread", FakeThread())
    if svc.provenance is None:
        ctx.provide("provenance", FakeProvenanceStore())
