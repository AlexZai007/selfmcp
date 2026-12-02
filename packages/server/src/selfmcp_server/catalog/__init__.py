"""WS3 catalog: ``CatalogStore`` (Postgres; in-memory under ``SELFMCP_USE_FAKES``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from selfmcp_server.catalog.core import CatalogBase, CatalogSettings
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.catalog.store import PgCatalogStore

if TYPE_CHECKING:
    from selfmcp_core.contracts import ToolProvider
    from selfmcp_server.app import AppContext

log = logging.getLogger(__name__)
DEPLOYED_ENVS = frozenset({"prod", "fakevps"})

__all__ = ["CatalogBase", "CatalogSettings", "MemoryCatalogStore", "PgCatalogStore",
           "register", "sync_provider"]


async def sync_provider(store: CatalogBase, provider: ToolProvider) -> None:
    tools = await provider.list_tools()
    await store.sync_upstream(provider.id, provider.namespace, tools, kind=provider.kind)


def register(ctx: AppContext) -> None:
    settings = CatalogSettings()
    # Deployed stacks refuse to start without the thesaurus (silent degradation would break
    # tags, capability lines and RU/EN discovery); dev and test only warn.
    required = ctx.settings.env in DEPLOYED_ENVS
    store: CatalogBase
    if ctx.settings.use_fakes:  # no database in fakes mode, same logic in memory
        store = MemoryCatalogStore(settings=settings, events=lambda: ctx.services.events,
                                   require_thesaurus=required)
    else:
        store = PgCatalogStore(lambda: ctx.sessions, settings=settings,
                               events=lambda: ctx.services.events, require_thesaurus=required)
    ctx.provide("catalog", store)

    if not settings.sync_builtins:
        return

    async def sync_builtins() -> None:
        """Builtin providers (notes, ...) are upstreams of kind builtin (ARCH §3.2).

        When the gateway registry is present it owns this sync (ADR 0008 §4); we only
        fill in for setups without it (fakes, front-only tests).
        """
        if ctx.services.upstreams is not None:
            return
        for provider in ctx.services.builtin_providers:
            try:
                await sync_provider(store, provider)
            except Exception:
                log.exception("builtin provider sync failed",
                              extra={"fields": {"upstream": provider.id}})
                continue

            async def resync(p: ToolProvider = provider) -> None:
                try:
                    await sync_provider(store, p)
                except Exception:
                    log.exception("builtin provider re-sync failed")

            provider.on_tools_changed(resync)

    ctx.on_startup(sync_builtins)
