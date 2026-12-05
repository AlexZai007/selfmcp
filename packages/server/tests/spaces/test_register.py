"""``register(ctx)``: slot ``spaces``, the owner's ``spaces_*`` provider, ``NotesGuard``
around the builtin notes provider (memory store with fakes)."""

from __future__ import annotations

import pytest

from selfmcp_server.app import build_context
from selfmcp_server.modules.spaces import NotesGuard, SpacesModule, get_module

pytestmark = pytest.mark.m7


def test_register_wraps_notes_and_fills_the_slot(settings):
    ctx = build_context(settings, modules=["selfmcp_server.modules.notes",
                                           "selfmcp_server.modules.spaces"])
    mod = get_module(ctx)
    assert isinstance(mod, SpacesModule) and ctx.services.spaces is mod  # type: ignore[attr-defined]
    ids = {p.id: p for p in ctx.services.builtin_providers}
    assert isinstance(ids["builtin_notes"], NotesGuard)
    assert "builtin_spaces" in ids
    svc = ctx.services
    assert (svc.thread, svc.provenance, svc.link_registry) == (  # type: ignore[attr-defined]
        mod.thread, mod.provenance, mod.registry)


async def test_the_slot_is_a_space_service(settings):
    from selfmcp_core.testing.fakes import principal

    ctx = build_context(settings, modules=["selfmcp_server.modules.spaces"])
    assert (await ctx.services.spaces.scope_for(principal())).unrestricted  # type: ignore[attr-defined]


def test_memory_store_is_refused_in_prod(settings, monkeypatch):
    monkeypatch.setenv("SELFMCP_SPACES_STORE", "memory")
    prod = settings.model_copy(update={"env": "prod", "use_fakes": False})
    with pytest.raises(Exception, match="refused in prod"):
        build_context(prod, modules=["selfmcp_server.modules.spaces"])
