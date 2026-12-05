"""Vault module (WS-Vault, PLAN M3): the app's side of vaultd — the client, the builtin
``vault_*`` tools and the reveal subject for the approve page."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from selfmcp_core.contracts.vault import VaultClient
from selfmcp_core.vault_secrets import VaultSecrets
from selfmcp_server.modules.vault.activity import AwakeBy, KeepAwake
from selfmcp_server.modules.vault.provider import VaultProvider
from selfmcp_server.modules.vault.service import (
    RevealRequest,
    RevealSubject,
    VaultService,
    VaultToolError,
)
from selfmcp_server.modules.vault.settings import VaultSettings

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["AwakeBy", "KeepAwake", "RevealRequest", "RevealSubject", "VaultModule",
           "VaultProvider", "VaultService", "VaultSettings", "VaultToolError", "build", "get",
           "register"]
log = logging.getLogger(__name__)


@dataclass
class VaultModule:
    """What other modules take from here: ``client`` (``VaultClient``), ``secrets``
    (``SecretResolver`` + ``SecretSink``), ``service``, ``subject`` (approve page) and
    ``awake`` (which connection last kept the vault awake, for Home)."""

    client: VaultClient
    secrets: VaultSecrets
    service: VaultService
    provider: VaultProvider
    subject: RevealSubject
    awake: KeepAwake = field(default_factory=KeepAwake)


def build(ctx: AppContext, settings: VaultSettings | None = None,
          client: VaultClient | None = None) -> VaultModule | None:
    vs = settings or VaultSettings()
    if client is None:
        if vs.enabled == "off":
            return None
        if ctx.settings.use_fakes:
            from selfmcp_core.testing.m3_fakes import FakeVault

            client = FakeVault.unlocked(clock=ctx.clock)
        elif vs.enabled == "on" or os.path.exists(vs.socket):
            from selfmcp_vaultd.client import VaultdClient

            client = VaultdClient(vs.socket, role=vs.role, timeout=vs.timeout_s)
        else:
            return None
    service = VaultService(client, settings=vs, clock=ctx.clock,
                           public_url=ctx.settings.public_url)
    service.permissions = lambda: getattr(ctx.services, "permissions", None)  # ADR 0096
    return VaultModule(client, VaultSecrets(client), service, VaultProvider(service),
                       RevealSubject(service))


def get(ctx: AppContext) -> VaultModule | None:
    """The registered module, or None when the vault is not enabled in this process."""
    return getattr(ctx, "vault_module", None)


def register(ctx: AppContext) -> None:
    module = build(ctx)
    if module is None:
        log.info("vault module is off: no vaultd socket (SELFMCP_VAULT_SOCKET)")
        return
    ctx.vault_module = module  # type: ignore[attr-defined]
    if ctx.services.vault is None:  # the slot approvals, outbox, connectors and panel read
        ctx.provide("vault", module.client)
    ctx.add_builtin_provider(module.provider)

    async def refresh() -> None:
        await module.secrets.refresh()  # sets ``locked`` for overview / tiering

    async def close() -> None:
        closer = getattr(module.client, "close", None)
        if closer is not None:
            await closer()

    ctx.on_startup(refresh)
    ctx.on_shutdown(close)
