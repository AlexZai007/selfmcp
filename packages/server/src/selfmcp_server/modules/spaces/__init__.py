"""Spaces module (WS-Spaces, PLAN M7; ARCH §15A; ADR 0088).

``register(ctx)``: ``SpacesModule`` in slot ``spaces`` (service, thread, provenance, link
registry; also slots ``thread``, ``provenance``, ``link_registry``), the owner's
``spaces_*`` builtin tools, and ``NotesGuard`` around the builtin notes provider
(owner side: provenance, moves, tainted writes; ADR 0091). Register after
``modules.notes`` and before ``guest_front`` and ``mcp_front``.
"""

from __future__ import annotations

import uuid
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.spaces import RevokeReport, ShareLink, SpaceScope, free_destination
from selfmcp_server.modules.spaces.provenance import (
    NotesGuard,
    RepoProvenanceStore,
    TaintCheck,
    TaintMark,
)
from selfmcp_server.modules.spaces.provider import SpacesProvider
from selfmcp_server.modules.spaces.registry import LinkRegistry
from selfmcp_server.modules.spaces.repo import MemorySpaceRepo, SpaceRepo
from selfmcp_server.modules.spaces.service import (
    Spaces,
    SpacesError,
    ToolInfo,
    ToolLookup,
    tool_info_from_entry,
)
from selfmcp_server.modules.spaces.sql import SqlSpaceRepo
from selfmcp_server.modules.spaces.thread import RepoThread, ThreadService

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["LinkRegistry", "MemorySpaceRepo", "NotesGuard", "RepoProvenanceStore",
           "RepoThread", "Spaces", "SpacesError", "SpacesModule", "SpacesProvider",
           "SpacesSettings", "SqlSpaceRepo", "ThreadService", "ToolInfo", "build_module",
           "free_destination", "get_module", "register",
           "tool_info_from_entry", "wrap_notes"]

NOTES_PROVIDER_ID = "builtin_notes"
_MODULES: weakref.WeakKeyDictionary[AppContext, SpacesModule] = weakref.WeakKeyDictionary()


class SpacesSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_SPACES_", extra="ignore",
                                      frozen=True)

    store: Literal["auto", "postgres", "memory"] = "auto"


@dataclass
class SpacesModule:
    """Slot ``spaces``. Itself a ``contracts.spaces.SpaceService`` (it delegates), so
    consumers that expect the service in the slot (the gateway) work unchanged."""

    service: Spaces  # contracts.spaces.SpaceService + owner setup (Share screen)
    thread: ThreadService
    provenance: RepoProvenanceStore  # contracts.spaces.ProvenanceStore
    registry: LinkRegistry  # contracts.spaces.LinkRegistry
    repo: SpaceRepo

    async def scope_for(self, principal: Principal) -> SpaceScope:
        return await self.service.scope_for(principal)

    async def resolve_link(self, token: str) -> ShareLink:
        return await self.service.resolve_link(token)

    async def revoke(self, link_id: uuid.UUID, *, actor: str) -> RevokeReport:
        return await self.service.revoke(link_id, actor=actor)


def get_module(ctx: AppContext) -> SpacesModule | None:
    return _MODULES.get(ctx)


def build_module(repo: SpaceRepo, *, clock: object = None,
                 tool_lookup: ToolLookup | None = None,
                 registry: LinkRegistry | None = None) -> SpacesModule:
    from selfmcp_core.clock import Clock, system_clock

    clk: Clock = clock if clock is not None else system_clock  # type: ignore[assignment]
    reg = registry or LinkRegistry()
    service = Spaces(repo, registry=reg, clock=clk, tool_lookup=tool_lookup)
    thread = ThreadService(RepoThread(repo, clk), service, repo, clk)
    return SpacesModule(service, thread, RepoProvenanceStore(repo, clk), reg, repo)


def _repo(ctx: AppContext, settings: SpacesSettings) -> SpaceRepo:
    memory = settings.store == "memory" or (settings.store == "auto"
                                            and ctx.settings.use_fakes)
    if memory:
        if ctx.settings.env == "prod":
            raise RuntimeError("SELFMCP_SPACES_STORE=memory is refused in prod")
        repo = MemorySpaceRepo()
        outbox = ctx.services.outbox
        store = getattr(outbox, "store", None)
        if store is not None and hasattr(store, "rows"):  # the outbox runs in memory too
            repo.drafts = store
        return repo
    return SqlSpaceRepo(lambda: ctx.sessions)


def register(ctx: AppContext) -> None:
    from selfmcp_server.modules.skills import provide_slot

    async def lookup(exposed_name: str) -> ToolInfo | None:
        catalog = ctx.services.catalog
        if catalog is None:
            return None
        entry = await catalog.get(exposed_name)
        if entry is None:
            return None
        upstreams = ctx.services.upstreams
        getter = getattr(upstreams, "provider", None)
        provider = getter(entry.upstream_id) if getter is not None else None
        return tool_info_from_entry(entry, provider_kind=getattr(provider, "kind", None))

    async def taint(connection_id: uuid.UUID) -> None:
        tracker = ctx.services.taint
        if tracker is not None:
            await tracker.mark(connection_id, "untrusted_content")

    async def tainted(connection_id: uuid.UUID) -> bool:
        tracker = ctx.services.taint
        return tracker is not None and await tracker.tainted(connection_id) is not None

    mod = build_module(_repo(ctx, SpacesSettings()), clock=ctx.clock, tool_lookup=lookup)
    _MODULES[ctx] = mod
    provide_slot(ctx, "spaces", mod)
    provide_slot(ctx, "thread", mod.thread)  # has post_as/read_as (contract + policy)
    provide_slot(ctx, "provenance", mod.provenance)
    provide_slot(ctx, "link_registry", mod.registry)
    ctx.add_builtin_provider(SpacesProvider(mod.service, mod.thread, taint=taint))
    wrap_notes(ctx, mod, taint, tainted)


def wrap_notes(ctx: AppContext, mod: SpacesModule, taint: TaintMark | None,
               tainted: TaintCheck | None = None) -> bool:
    """Replace the builtin notes provider with ``NotesGuard`` around it (same id)."""
    providers = ctx.services.builtin_providers
    for i, p in enumerate(providers):
        if getattr(p, "id", None) == NOTES_PROVIDER_ID and not isinstance(p, NotesGuard):
            providers[i] = NotesGuard(p, mod.service, mod.provenance, taint=taint,
                                      tainted=tainted,
                                      guest_readable=mod.service.guest_readable_note)
            return True
    return False
