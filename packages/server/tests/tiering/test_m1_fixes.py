"""WS-C6 fixes in tiering: F1 (per-principal visibility + cache key) and F6 (cold start
from built-ins + manifest hints, no service names in core)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import FakeCallLog, guest, principal, tool_def
from selfmcp_server.auth.scopes import preset_scopes
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.tiering.coldstart import MAX_PER_INSTANCE, ColdStartHint, cold_start_names
from selfmcp_server.tiering.settings import COLD_START, TieringSettings
from selfmcp_server.tiering.view import Tiering
from selfmcp_server.tiering.visibility import can_see, view_key, visible

pytestmark = pytest.mark.m2a
NOW = datetime(2026, 3, 1, 4, 0, tzinfo=UTC)


async def stack(hints: list[ColdStartHint] | None = None) -> tuple[MemoryCatalogStore, Tiering]:
    store = MemoryCatalogStore()
    await store.sync_upstream("u_nt", "notes", [tool_def("notes_search"), tool_def("notes_read"),
                                                tool_def("notes_write", effect="write")])
    await store.sync_upstream("u_a", "alpha", [tool_def("find"), tool_def("look"),
                                               tool_def("peek"), tool_def("post", effect=None),
                                               tool_def("__setup", effect="write")])
    await store.sync_upstream("u_b", "beta", [tool_def("find")])

    class Hints:
        async def cold_start_hints(self) -> list[ColdStartHint]:
            return list(hints or [])

    src = Hints()
    engine = Tiering(store, settings=TieringSettings(view_ttl_s=60), calllog=FakeCallLog,
                     clock=FrozenClock(NOW), hints=lambda: src)
    return store, engine


# ------------------------------------------------------------------ F1

async def test_view_cache_is_keyed_by_visibility() -> None:
    _, engine = await stack()
    owner = principal(mode="full")
    ro = dataclasses.replace(owner, scopes=preset_scopes("read-only"))
    full_names = {t["name"] for t in (await engine.view(owner)).tools}
    ro_names = {t["name"] for t in (await engine.view(ro)).tools}  # same mode+family
    assert {"alpha__post", "notes_write"} <= full_names
    assert not {"alpha__post", "notes_write"} & ro_names and "alpha__find" in ro_names
    assert view_key(owner) != view_key(ro)
    assert await engine.direct_names(ro) == ro_names & await engine.direct_names(owner)
    assert "alpha__post" not in await engine.direct_names(ro)


async def test_reserved_tools_and_guests_never_visible() -> None:
    store, engine = await stack()
    entries = await store.active()
    assert any(e.name == "__setup" for e in entries)
    assert not any(e.name == "__setup" for e in visible(principal(), entries))
    tools = {t["name"] for t in (await engine.view(principal(mode="full"))).tools}
    assert not any(n.endswith("__setup") for n in tools)
    assert visible(guest(scopes=frozenset({"mcp"})), entries) == []
    assert all(not can_see(guest(), e) for e in entries)
    cap = await engine.capability_map_for(dataclasses.replace(
        principal(), scopes=preset_scopes("read-only")))
    assert isinstance(cap, str)


async def test_capability_map_follows_visibility() -> None:
    _, engine = await stack()
    owner_map = await engine.capability_map_for(principal())
    ro_map = await engine.capability_map_for(dataclasses.replace(
        principal(), scopes=frozenset({"notes:read"})))
    assert "alpha" in owner_map and "alpha" not in ro_map


# ------------------------------------------------------------------ F6

def test_builtin_cold_start_is_notes_only() -> None:
    assert COLD_START == ("notes_search", "notes_read", "notes_write")


async def test_cold_start_hints_trust_and_cap() -> None:
    store, _ = await stack()
    entries = await store.active()
    hints = [ColdStartHint("u_a", "find", "first_party"), ColdStartHint("u_a", "look", "curated"),
             ColdStartHint("u_a", "peek", "first_party"),  # third of one instance: dropped
             ColdStartHint("u_b", "find", "community"),  # untrusted hint: ignored
             ColdStartHint("u_a", "__setup", "first_party"),  # reserved: ignored
             ColdStartHint("u_zz", "gone", "first_party")]  # unknown: ignored
    names = cold_start_names(COLD_START, hints, entries)
    assert names == ["notes_search", "notes_read", "notes_write", "alpha__find", "alpha__look"]
    assert MAX_PER_INSTANCE == 2


async def test_recompute_uses_hints_on_cold_start() -> None:
    hints = [ColdStartHint("u_a", "find", "first_party"),
             ColdStartHint("u_b", "find", "community")]
    store, engine = await stack(hints)
    change = await engine.recompute_now()
    pinned = {e.exposed_name for e in await store.active() if e.pinned_auto}
    assert pinned == {"notes_search", "notes_read", "notes_write", "alpha__find"}
    assert change.published


async def test_broken_hint_source_never_blocks_recompute() -> None:
    store, engine = await stack()

    class Broken:
        async def cold_start_hints(self) -> list[ColdStartHint]:
            raise RuntimeError("registry down")

    engine._hints = lambda: Broken()
    await engine.recompute_now()
    pinned = {e.exposed_name for e in await store.active() if e.pinned_auto}
    assert pinned == {"notes_search", "notes_read", "notes_write"}
