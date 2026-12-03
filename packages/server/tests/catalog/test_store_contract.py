"""CatalogStore behaviour, identical for the in-memory and the Postgres store."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from selfmcp_core.db.engine import create_engine, session_factory
from selfmcp_core.events import LocalEventBus
from selfmcp_core.testing.fakes import tool_def
from selfmcp_server.catalog.fixtures import catalog300
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.catalog.store import PgCatalogStore


@pytest.fixture(params=["memory", pytest.param("pg", marks=pytest.mark.integration)])
async def store_and_bus(request):
    bus = LocalEventBus()
    if request.param == "memory":
        yield MemoryCatalogStore(events=lambda: bus), bus
        return
    engine = create_engine(request.getfixturevalue("db_settings"))
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE tool_catalog, upstream CASCADE"))
        await conn.execute(text("UPDATE catalog_state SET version = 0, capability_map = '', "
                                "pins_published_at = NULL WHERE id = 1"))
    from selfmcp_server.catalog.core import CatalogSettings

    store = PgCatalogStore(session_factory(engine), events=lambda: bus,
                           settings=CatalogSettings(refresh_interval_s=0))
    yield store, bus
    await engine.dispose()


async def test_sync_lifecycle(store_and_bus):
    store, bus = store_and_bus
    a, b = tool_def("echo", "Echo text back."), tool_def("add", "Add two numbers.")
    # builtin: no definition pinning (test_m4_poisoning covers guarded upstreams); later
    # calls without ``kind`` keep the recorded one
    d = await store.sync_upstream("u_fx", "fx", [a, b], kind="builtin")
    assert sorted(d.added) == ["fx__add", "fx__echo"] and d.version == 1
    assert bus.published[-1] == ("catalog_changed", 1)
    first = await store.get("fx__echo")
    assert first is not None and first.status == "active" and first.effect == "read"

    d = await store.sync_upstream("u_fx", "fx", [a, b])  # no-op: no bump, no event
    assert d.is_empty and d.unchanged == 2 and d.version == 1 and len(bus.published) == 1

    changed = tool_def("echo", "Echo text back, louder.")
    d = await store.sync_upstream("u_fx", "fx", [changed])
    assert d.changed == ["fx__echo"] and d.gone == ["fx__add"] and d.version == 2
    assert (await store.get("fx__echo")).id == first.id  # stable id
    assert await store.get("fx__add") is None
    assert [e.exposed_name for e in await store.active()] == ["fx__echo"]

    d = await store.sync_upstream("u_fx", "fx", [changed, b])  # comes back on its row
    assert d.added == ["fx__add"]
    assert (await store.get("fx__add")).status == "active"
    assert await store.version() == 3


async def test_unclassified_effect_is_send_and_map(store_and_bus):
    store, _ = store_and_bus
    await store.sync_upstream("u_tg", "tg", [tool_def("send_message", "Send a Telegram "
                                                      "message.", effect=None)])
    e = await store.get("tg__send_message")
    assert e.effect == "send"
    cap = await store.capability_map()
    assert cap.startswith("tg - ") and "send-with-confirm" in cap and "(1 tool)" in cap


async def test_search_and_resolve(store_and_bus):
    store, _ = store_and_bus
    for ns, tools in catalog300().items():
        await store.sync_upstream(f"u_{ns}", ns, tools)
    assert len(await store.active()) == 300
    names = [h.entry.exposed_name for h in await store.search("видео")]
    assert "media__veo_create" in names
    r = await store.resolve("veo_create")
    assert r.how == "native" and r.entry.exposed_name == "media__veo_create"
    assert len(await store.capability_map()) <= 1000


async def test_pins_roundtrip(store_and_bus):
    store, bus = store_and_bus
    await store.sync_upstream("u_fx", "fx", [tool_def("a"), tool_def("b")])
    now = datetime(2026, 1, 2, tzinfo=UTC)
    v = await store.apply_pins(None, {"fx__a": 3.5}, now)  # scores only: no bump
    assert v == await store.version() and len(bus.published) == 1
    assert (await store.scores()) == {"fx__a": 3.5}
    v = await store.apply_pins({"fx__a"}, {"fx__a": 3.5}, now)
    assert v == 2 and bus.published[-1] == ("catalog_changed", 2)
    assert (await store.get("fx__a")).pinned_auto and not (await store.get("fx__b")).pinned_auto
    assert (await store.snapshot()).pins_published_at == now
    v = await store.set_manual_pin("fx__b", True)
    assert v == 3 and (await store.get("fx__b")).pinned_manual
    with pytest.raises(KeyError):
        await store.set_manual_pin("fx__nope", True)


async def test_exposed_names_unique_across_upstreams(store_and_bus):
    store, _ = store_and_bus
    await store.sync_upstream("u_one", "dup", [tool_def("x")])
    await store.sync_upstream("u_two", "dup2", [tool_def("x")])
    names = [e.exposed_name for e in await store.active()]
    assert len(names) == len(set(names)) == 2


async def _set_status(store, exposed: str, status: str) -> None:
    if isinstance(store, MemoryCatalogStore):
        row = next(e for e in store._rows.values() if e.exposed_name == exposed)
        row.status = status
        store._snap = None
        return
    async with store.sessions() as s, s.begin():
        await s.execute(text("UPDATE tool_catalog SET status = :s WHERE exposed_name = :n"),
                        {"s": status, "n": exposed})
    store._snap = None


@pytest.mark.parametrize("held", ["quarantined", "changed"])
async def test_resync_never_releases_held_tools(store_and_bus, held):
    store, bus = store_and_bus
    a = tool_def("echo", "Echo text back.")
    await store.sync_upstream("u_fx", "fx", [a, tool_def("add", "Add two numbers.")])
    await _set_status(store, "fx__echo", held)
    n_events = len(bus.published)
    for tools in ([a, tool_def("add", "Add two numbers.")],
                  [tool_def("echo", "Echo, now different."), tool_def("add", "Add two numbers.")]):
        d = await store.sync_upstream("u_fx", "fx", tools)
        assert "fx__echo" not in d.added + d.changed
        assert await store.get("fx__echo") is None  # still held, not callable
        rows = (await store.snapshot()).entries
        echo = next(e for e in rows if e.exposed_name == "fx__echo")
        assert echo.status == held and echo.description == "Echo text back."
    d = await store.sync_upstream("u_fx", "fx", [tool_def("add", "Add two numbers.")])
    assert "fx__echo" not in d.gone  # disappearing upstream does not clear the hold either
    assert len(bus.published) == n_events


async def test_scores_reach_an_already_loaded_snapshot(store_and_bus):
    store, _ = store_and_bus
    await store.sync_upstream("u_fx", "fx", [tool_def("a"), tool_def("b")])
    assert await store.scores() == {}  # snapshot loaded and cached
    now = datetime(2026, 1, 2, tzinfo=UTC)
    v = await store.version()
    await store.apply_pins(None, {"fx__b": 2.0}, now)
    assert await store.version() == v and await store.scores() == {"fx__b": 2.0}
    if isinstance(store, PgCatalogStore):  # another process (web vs worker) sees them too
        from selfmcp_server.catalog.core import CatalogSettings

        other = PgCatalogStore(store.sessions, settings=CatalogSettings(refresh_interval_s=0))
        assert await other.scores() == {"fx__b": 2.0}
        await store.apply_pins(None, {"fx__a": 1.0}, now)
        assert await other.scores() == {"fx__a": 1.0}
