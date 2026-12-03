"""WS-C5 Devices + identity (ARCH §5.5-5.6, ADR 0018, ADR 0020 #27-#33, ADR 0021).

``register(ctx)`` must run after ``selfmcp_server.auth``. It:
- attaches the device registry + consent settings to the auth service (consent picker),
- wraps the ``token_verifier`` slot with ``DeviceAwareVerifier`` (principal id, verified
  flag and device snapshot from the credential; revoked devices are refused),
- adds ``POST /api/device/facts`` and the ``selfmcp device`` CLI group.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING

from selfmcp_server.devices.applies import Applicability, skill_preamble, spec_from_front_matter
from selfmcp_server.devices.cli import build_device_cli
from selfmcp_server.devices.config import ConsentSettings
from selfmcp_server.devices.consent import ConsentDevices, attach, consent_devices
from selfmcp_server.devices.identity import (
    DeviceAwareVerifier,
    commit_author,
    device_from_token,
    other_devices_from_token,
)
from selfmcp_server.devices.registry import (
    DeviceRegistryExt,
    MemoryDeviceRegistry,
    SqlDeviceRegistry,
    registry_for,
)
from selfmcp_server.devices.routes import build_router

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.auth.service import AuthService

__all__ = ["Applicability", "ConsentSettings", "DeviceAwareVerifier", "MemoryDeviceRegistry",
           "SqlDeviceRegistry", "commit_author", "consent_devices", "device_from_token",
           "get_registry", "make_register", "other_devices_from_token", "register",
           "skill_preamble", "spec_from_front_matter"]

log = logging.getLogger(__name__)


def get_registry(svc: AuthService) -> DeviceRegistryExt | None:
    got = consent_devices(svc)
    return got.registry if got is not None else None


def make_register(*, settings: ConsentSettings | None = None,
                  registry: DeviceRegistryExt | None = None,
                  ) -> Callable[[AppContext], None]:
    def _register(ctx: AppContext) -> None:
        from selfmcp_server.auth import get_service
        from selfmcp_server.auth.store_sql import SqlAuthStore

        try:
            svc = get_service(ctx)
        except KeyError:
            log.warning("devices: auth module not registered; devices disabled")
            return
        reg = registry or registry_for(svc, lambda: ctx.sessions)
        attach(svc, ConsentDevices(reg, settings or ConsentSettings()))
        ctx.provide("devices", reg)
        inner = ctx.services.token_verifier
        ctx.provide("token_verifier", DeviceAwareVerifier(inner, reg), override=True)
        # The facts route sees guests so it can answer 403 itself (IMP-4).
        ctx.include_router(build_router(DeviceAwareVerifier(inner, reg, allow_facts_only=True,
                                                            allow_guests=True)))
        sql = isinstance(svc.store, SqlAuthStore)

        def source() -> AbstractAsyncContextManager[tuple[AuthService, DeviceRegistryExt]]:
            return _cli_source(ctx, svc, reg, sql=sql)

        ctx.add_cli(build_device_cli(source), "device")

    return _register


@asynccontextmanager
async def _cli_source(ctx: AppContext, svc: AuthService, reg: DeviceRegistryExt, *,
                      sql: bool) -> AsyncIterator[tuple[AuthService, DeviceRegistryExt]]:
    """CLI commands run in a fresh event loop each, so they get a fresh engine."""
    if not sql:
        yield svc, reg
        return
    from selfmcp_core.db.engine import create_engine, session_factory
    from selfmcp_server.auth.service import AuthService as _Svc
    from selfmcp_server.auth.store_sql import SqlAuthStore

    engine = create_engine(ctx.settings)
    sessions = session_factory(engine)
    try:
        fresh = _Svc(ctx.settings, svc.config, SqlAuthStore(lambda: sessions), svc.clock,
                     fetcher=svc.clients.fetcher)
        yield fresh, SqlDeviceRegistry(lambda: sessions, fresh)
    finally:
        await engine.dispose()


register = make_register()
