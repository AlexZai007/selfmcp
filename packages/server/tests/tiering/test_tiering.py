"""Tiering: golden auto-pins from synthetic call history, modes, per-principal views."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import CallRecord
from selfmcp_core.testing.fakes import FakeCallLog, StaticProfile, principal, tool_def
from selfmcp_server.catalog.fixtures import catalog300
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES
from selfmcp_server.tiering import pins
from selfmcp_server.tiering.modes import ALWAYS_LOAD
from selfmcp_server.tiering.settings import TieringSettings
from selfmcp_server.tiering.view import Tiering

NOW = datetime(2026, 3, 1, 4, 0, tzinfo=UTC)


def rec(tool: str, ago: timedelta, *, eval_run_id: str | None = None) -> CallRecord:
    return CallRecord(ts=NOW - ago, call_id="c", client_connection_id=None,
                      client_family="codex", client_mode="compact",
                      protocol_version="2026-07-28", tool=tool, upstream=None, tier="catalog",
                      via="call_tool", args_hash=b"", args_size=0, duration_ms=1, status="ok",
                      eval_run_id=eval_run_id)


async def setup(names: list[str], **settings) -> tuple[MemoryCatalogStore, FakeCallLog, Tiering]:
    store = MemoryCatalogStore()
    await store.sync_upstream("u_fx", "fx", [tool_def(n) for n in names])
    calllog = FakeCallLog()
    engine = Tiering(store, settings=TieringSettings(**settings), calllog=lambda: calllog,
                     clock=FrozenClock(NOW))
    return store, calllog, engine


# ------------------------------------------------------------------ scores

def test_score_half_life_and_recent_bonus():
    s = TieringSettings()
    usage = {"a": [NOW - timedelta(hours=1)],  # 0.5**(1/72) + 2.0 bonus
             "b": [NOW - timedelta(days=3)] * 2,  # 2 x 0.5
             "c": [NOW - timedelta(days=15)]}  # outside the 14 d window
    scores = pins.compute_scores(usage, NOW, s)
    assert scores["a"] == pytest.approx(0.5 ** (1 / 72) + 2.0, rel=1e-6)
    assert scores["b"] == pytest.approx(1.0)
    assert "c" not in scores


async def test_golden_pins():
    names = [f"t{i:02d}" for i in range(30)] + ["notes_search"]
    store, calllog, engine = await setup(names, pin_k=4)
    await store.set_manual_pin("fx__t29", True)  # manual pin takes one of K=4 slots
    history = {
        "fx__t00": [timedelta(hours=2)],                    # 2.99 (recent bonus)
        "fx__t01": [timedelta(days=d) for d in (1, 2, 3)],  # 0.79+0.63+0.5 = 1.92
        "fx__t02": [timedelta(days=1.5)] * 2,               # 1.41
        "fx__t03": [timedelta(days=6)] * 3,                 # 0.75  (< 1.0)
        "fx__t04": [timedelta(days=0.5)] * 1,               # 0.89 + 2 = 2.89
        "fx__t05": [timedelta(days=10)] * 9,                # 0.89  (< 1.0)
    }
    for tool, ages in history.items():
        for ago in ages:
            await calllog.record(rec(tool, ago))
    for _ in range(50):  # eval traffic never counts
        await calllog.record(rec("fx__t10", timedelta(hours=1), eval_run_id="run-1"))
    change = await engine.recompute_pins(NOW)
    assert change.published
    assert change.pinned == ["fx__t00", "fx__t01", "fx__t04"]  # top 3 by score >= 1.0
    pinned = {e.exposed_name for e in await store.active() if e.pinned_auto}
    assert pinned == {"fx__t00", "fx__t01", "fx__t04"}
    scores = await store.scores()
    assert scores["fx__t02"] == pytest.approx(2 * 0.5 ** 0.5, rel=1e-4)
    assert "fx__t10" not in scores


async def test_publish_throttle_and_demotion():
    store, calllog, engine = await setup(["a", "b", "c"], pin_k=3)
    await calllog.record(rec("fx__a", timedelta(hours=1)))
    first = await engine.recompute_pins(NOW)
    assert first.published and first.pinned == ["fx__a"]
    v = await store.version()

    await calllog.record(rec("fx__b", timedelta(hours=-1)))  # new favourite an hour later
    later = NOW + timedelta(hours=2)
    throttled = await engine.recompute_pins(later)
    assert not throttled.published and throttled.pinned == ["fx__b"]
    assert await store.version() == v  # nothing reached clients

    # 8 days later: a and b have no call in the last 7 days -> demoted; c is fresh.
    calllog.records = [rec("fx__a", timedelta(0)), rec("fx__b", -timedelta(hours=1)),
                       rec("fx__c", -(timedelta(days=8) - timedelta(hours=1)))]
    day8 = NOW + timedelta(days=8)
    change = await engine.recompute_pins(day8)
    assert change.published
    assert "fx__a" in change.unpinned
    assert {e.exposed_name for e in await store.active() if e.pinned_auto} == {"fx__c"}


@pytest.mark.parametrize("jitter_s", [-5, -2, 0, 3, 7])
async def test_nightly_jitter_publishes_every_night(jitter_s):
    """The 04:00 job may start a few seconds earlier than the night before: not throttled."""
    _, calllog, engine = await setup(["a", "b"], pin_k=1)
    await calllog.record(rec("fx__a", timedelta(hours=1)))
    first = await engine.recompute_pins(NOW + timedelta(seconds=7))
    assert first.published and first.pinned == ["fx__a"]
    calllog.records = [rec("fx__b", -timedelta(hours=20))] * 3  # b becomes the favourite
    night2 = await engine.recompute_pins(NOW + timedelta(days=1, seconds=jitter_s))
    assert night2.published and night2.pinned == ["fx__b"] and night2.unpinned == ["fx__a"]


async def test_cold_start_pins_existing_defaults():
    store, _, engine = await setup(["x"])
    await store.sync_upstream("u_notes", "notes", [tool_def("notes_search"),
                                                   tool_def("notes_read")])
    change = await engine.recompute_pins(NOW)
    assert change.pinned == ["notes_read", "notes_search"] and change.published


async def test_manual_pins_survive_recompute():
    store, _, engine = await setup(["a", "b"])
    await store.set_manual_pin("fx__b", True)
    await engine.recompute_pins(NOW)
    e = await store.get("fx__b")
    assert e.pinned_manual and not e.pinned_auto


# ------------------------------------------------------------------ views

async def catalog_engine() -> tuple[MemoryCatalogStore, Tiering]:
    store = MemoryCatalogStore()
    for ns, tools in catalog300().items():
        await store.sync_upstream(f"u_{ns}", ns, tools)
    engine = Tiering(store, profile=lambda: StaticProfile("Fixture owner."))
    return store, engine


async def test_full_mode_cap_and_order():
    store, engine = await catalog_engine()
    await store.set_manual_pin("crm__upsert_contact", True)
    view = await engine.view(principal(mode="full", family="claude-code"))
    names = [t["name"] for t in view.tools]
    assert names[:7] == list(SERVICE_TOOL_NAMES)
    assert len(names) == 7 + 80
    assert names[7] == "crm__upsert_contact"  # pinned first
    pinned = view.tools[7]
    assert pinned["_meta"] == {ALWAYS_LOAD: True}
    unpinned = view.tools[8]
    assert "_meta" not in unpinned and "Tags:" in unpinned["description"][:300]
    assert names == [t["name"] for t in (await engine.view(
        principal(mode="full", family="claude-code"))).tools]  # deterministic
    assert len(view.instructions) <= 4000


async def test_compact_mode_lists_service_and_pinned_only():
    store, engine = await catalog_engine()
    p = principal(mode="compact", family="codex")
    assert [t["name"] for t in (await engine.view(p)).tools] == list(SERVICE_TOOL_NAMES)
    await store.set_manual_pin("media__veo_create", True)
    view = await engine.view(p)
    assert [t["name"] for t in view.tools][7:] == ["media__veo_create"]
    assert await engine.direct_names(p) == {"media__veo_create"}
    desc = view.tools[7]["description"]
    assert desc.startswith("SelfMCP (owner's hub): [media]") and "Tags:" not in desc
    assert "job id" in desc  # long_running hint


async def test_send_tools_say_draft():
    store, engine = await catalog_engine()
    await store.set_manual_pin("tg__send_message", True)
    view = await engine.view(principal(mode="compact"))
    tool = next(t for t in view.tools if t["name"] == "tg__send_message")
    assert "DRAFT" in tool["description"] and tool["annotations"]["readOnlyHint"] is False


async def test_view_instructions_follow_family_budget():
    _, engine = await catalog_engine()
    for fam, budget in (("claude-code", 4000), ("codex", 6000), ("claude-web", 12000),
                        ("other", 8000)):
        view = await engine.view(principal(family=fam))
        assert len(view.instructions) <= budget


def test_list_schema_keeps_typeless_properties():
    from selfmcp_server.tiering.modes import list_schema

    typeless = {"properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert list_schema(typeless) == {**typeless, "type": "object"}
    nullable = {"type": ["object", "null"], "properties": {"a": {}}}
    assert list_schema(nullable)["type"] == "object" and "a" in list_schema(nullable)["properties"]
    assert list_schema({"type": "string"}) == {"type": "object", "properties": {}}
    assert list_schema(None) == {"type": "object", "properties": {}}
    ok = {"type": "object", "properties": {}}
    assert list_schema(ok) is ok
