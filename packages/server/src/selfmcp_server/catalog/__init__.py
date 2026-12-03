"""WS3 catalog: ``CatalogStore`` (Postgres; in-memory under ``SELFMCP_USE_FAKES``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from selfmcp_core import ids
from selfmcp_core.contracts.inbox import InboxItem
from selfmcp_server.catalog.core import (
    CatalogBase,
    CatalogSettings,
    HeldTool,
    HoldCallback,
    ReleaseCallback,
    hold_notice_key,
)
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


def _hold_notices(ctx: AppContext) -> HoldCallback:
    """Held tools (quarantined / changed definition) become one Inbox notice each; the
    body carries ids and the core-written reason code only, never upstream text. The key
    names the hold (tool, status, definition): a new hold always files a fresh notice."""

    async def on_hold(held: list[HeldTool]) -> None:
        inbox = ctx.services.inbox
        if inbox is None:
            return
        now = ctx.clock.now()
        for h in held:
            await inbox.add(InboxItem(
                id=ids.inbox_notice_id(), kind="notice", topic="catalog.hold",
                status="pending", created_at=now, upstream_id=h.upstream_id,
                body={"tool": h.exposed_name, "status": h.status, "reason": h.reason[:80]},
                dedupe_key=hold_notice_key(h.exposed_name, h.status, h.def_hash)))

    return on_hold


def _close_hold_notices(ctx: AppContext) -> ReleaseCallback:
    """A released tool's pending ``catalog.hold`` notices are closed (``answered``): the
    owner decided, and a later hold must not find an old notice still open. Matched on
    the tool, not the key, so notices filed under an older key format close too."""

    async def on_release(released: HeldTool) -> None:
        inbox = ctx.services.inbox
        if inbox is None:
            return
        limit = max(50, await inbox.count_pending())
        for item in await inbox.list(status="pending", kinds=["notice"], limit=limit):
            if item.topic == "catalog.hold" and item.body.get("tool") == released.exposed_name:
                await inbox.resolve(item.id, "answered", via="inbox:panel")

    return on_release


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
    store.on_hold = _hold_notices(ctx)
    store.on_release = _close_hold_notices(ctx)
    if not ctx.settings.use_fakes:
        # ``catalog_annotate`` (M4, ADR 0052): words only, never over curated data
        from selfmcp_server.catalog.annotate import AnnotateProvider, PgAnnotations

        ctx.add_builtin_provider(AnnotateProvider(PgAnnotations(lambda: ctx.sessions,
                                                                catalog=store)))

    async def rescan() -> None:
        """Rows synced before the poisoning scan existed (or before a new rule) are scanned
        once per start; hits go on hold and reach the Inbox (ADR 0058)."""
        if ctx.process != "app":
            return
        try:
            await store.rescan()
        except Exception:
            log.exception("catalog rescan failed")

    ctx.on_startup(rescan)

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
