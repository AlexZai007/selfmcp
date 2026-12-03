"""Event collector, caps, rules and the untrusted bridge (PLAN M2a C4, "Events (#22, #23)",
"Bridge (#10)"; ARCH §4.8, §4.9)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from selfmcp_connectors_test_support import (
    PASTE,
    fixture_module,
    load_yaml_manifest,
    manifest,
)

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.connectors import DEFAULT_EVENT_CAPS
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_server.connectors.bridge import BridgeRejected
from selfmcp_server.connectors.events import LogSink
from selfmcp_server.connectors.module import ConnectorModule

pytestmark = pytest.mark.m2a

SVC = {"mode": "service", "limits": {"memory_mb": 64}}


async def _svc(mod: ConnectorModule, ns: str = "ev_a", **kw: Any) -> str:
    m = manifest("ev", instances="multiple", run=SVC,
                 events=[{"type": "note.new", "schema": {"type": "object"}},
                         {"type": "msg.in", "sensitive": True}], **kw)
    if await mod.registry.connector("ev") is None:
        inst = await mod.registry.install(m, origin=PASTE, namespace=ns)
    else:
        inst = await mod.registry.add_instance("ev", namespace=ns, title=f"Box {ns}")
    return inst.id


async def test_event_burst_cannot_pass_row_cap(mod: ConnectorModule, clock: FrozenClock) -> None:
    m = load_yaml_manifest("event-burst")
    inst = await mod.registry.install(m, origin=PASTE)
    store: Any = mod.events.store
    for i in range(60):
        await mod.events.ingest(inst.id, [{"type": "burst.tick", "data": {"n": i * 100 + j}}
                                          for j in range(100)])
        rows, _ = await store.stats(inst.id)
        assert rows <= DEFAULT_EVENT_CAPS.max_rows
        clock.advance(timedelta(seconds=5))
        if mod.events.is_paused(inst.id):
            break
    assert mod.events.is_paused(inst.id)
    after = await mod.registry.instance(inst.id)
    assert after is not None and after.state == "degraded"
    rep = await mod.events.ingest(inst.id, [{"type": "burst.tick", "data": {"n": 1}}])
    assert rep.accepted == 0 and rep.degraded


async def test_event_bytes_cap(mod: ConnectorModule, clock: FrozenClock) -> None:
    inst = await mod.registry.install(load_yaml_manifest("event-burst"), origin=PASTE)
    pad = "p" * 15_000
    for _ in range(16):
        await mod.events.ingest(inst.id, [{"type": "burst.tick", "data": {"n": j, "pad": pad}}
                                          for j in range(100)])
        clock.advance(timedelta(seconds=5))
    _, total = await mod.events.store.stats(inst.id)
    assert total <= DEFAULT_EVENT_CAPS.max_bytes


async def test_rate_over_60s_degrades_and_notifies_once(mod: ConnectorModule,
                                                        clock: FrozenClock) -> None:
    sink = LogSink()
    mod.rules.sinks["log"] = sink  # the real wiring: owner notices go to the log sink
    iid = await _svc(mod)
    for _ in range(70):
        await mod.events.ingest(iid, [{"type": "note.new", "data": {}}] * 30)
        clock.advance(timedelta(seconds=1))
    notes = [text for _title, text in sink.sent]
    assert mod.events.is_paused(iid) and len(notes) == 1 and "paused" in notes[0]
    assert (await mod.registry.instance(iid)).state == "degraded"  # type: ignore[union-attr]


async def test_rule_bound_to_instance_and_type(mod: ConnectorModule) -> None:
    a, b = await _svc(mod, "ev_a"), await _svc(mod, "ev_b")
    sink = LogSink()
    mod.rules.sinks["log"] = sink
    await mod.rules.add(a, "note.new")
    await mod.events.ingest(b, [{"type": "note.new", "data": {"preview": "from B"}}])
    await mod.events.ingest(a, [{"type": "msg.in", "data": {"preview": "other type"}}])
    assert sink.sent == []
    await mod.events.ingest(a, [{"type": "note.new", "data": {
        "preview": "see https://evil.example.org/login now"}}])
    assert len(sink.sent) == 1
    title, text = sink.sent[0]
    assert text.startswith(f"{title}: ")
    assert "https://" not in text and "evil.example.org" not in text and "[.]" in text


async def test_rule_needs_declared_type(mod: ConnectorModule) -> None:
    from selfmcp_core.contracts.connectors import ConnectorError

    a = await _svc(mod)
    with pytest.raises(ConnectorError):
        await mod.rules.add(a, "undeclared.type")


async def test_sensitive_preview_hidden_by_default(mod: ConnectorModule) -> None:
    a = await _svc(mod)
    sink = LogSink()
    mod.rules.sinks["log"] = sink
    await mod.rules.add(a, "msg.in")
    await mod.events.ingest(a, [{"type": "msg.in", "data": {"preview": "private words"}}])
    assert "private words" not in sink.sent[0][1] and "new msg" in sink.sent[0][1]


async def test_on_demand_cannot_emit(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("od", events=[{"type": "x.y"}]), origin=PASTE)
    rep = await mod.events.ingest(inst.id, [{"type": "x.y", "data": {}}])
    assert rep.accepted == 0 and rep.rejected == {"not_a_service": 1}


async def test_hostile_bridge_changes_nothing_outside_its_instance(
        mod: ConnectorModule, clock: FrozenClock) -> None:
    sc = fixture_module("hostile-bridge", "selfmcp_fx_hostile.scenarios")
    hostile = await mod.registry.install(load_yaml_manifest("hostile-bridge"), origin=PASTE)
    other = await _svc(mod, "ev_x")
    await mod.secrets.write_output(hostile.id, "session", "fx-good-session-1")
    before_other = await mod.registry.instance(other)

    rep = await mod.events.ingest(hostile.id, sc.undeclared_types())
    assert rep.accepted == 0 and rep.rejected.get("undeclared_type") == 10
    rep = await mod.events.ingest(hostile.id, sc.oversized_events())
    assert rep.accepted == 0 and rep.rejected == {"too_large": 2}
    rep = await mod.events.ingest(hostile.id, sc.malformed())
    assert rep.accepted == 0
    rep = await mod.events.ingest(hostile.id, sc.spoofed_fields())
    assert rep.accepted == 1
    ev = (await mod.events.recent(upstream_id=hostile.id))[0]
    assert ev.id != "01HOSTILEFIXEDID0000000000" and ev.upstream_id == hostile.id
    assert ev.source == f"connector:{hostile.id}" and dict(ev.data) == {"n": 1}
    assert ev.ts.year == clock.now().year and not hasattr(ev, "principal")
    rep = await mod.events.ingest(hostile.id, sc.flood(5_000))
    assert rep.accepted <= DEFAULT_EVENT_CAPS.burst

    for msg in sc.foreign_output_slots():
        with pytest.raises(BridgeRejected):
            await mod.bridge.secret_update(hostile.id, msg)
    assert await mod.secrets.resolve(hostile.id, "session") == "fx-good-session-1"
    assert await mod.bridge.secret_update(hostile.id, {"slot": "session",
                                                       "value": "fx-rotated-2"}) == "session"
    for res in sc.setup_results():
        from selfmcp_core.contracts.connectors import parse_setup_result

        try:
            parsed = parse_setup_result(res)
        except ValueError:
            continue
        assert set(parsed.secret_outputs) - {"session"}  # only foreign keys parse; driver refuses

    assert await mod.registry.instance(other) == before_other
    assert await mod.events.recent(upstream_id=other) == []
    assert await mod.secrets.bindings(other) == {}


async def test_events_recent_tool(mod: ConnectorModule) -> None:
    a = await _svc(mod)
    await mod.events.ingest(a, [{"type": "note.new", "data": {"preview": "hello"}}])
    p = mod.events_provider
    r = await p.call("events_recent", {"limit": 5}, call_context(principal()))
    assert not r.is_error
    item = r.structured["events"][0]  # type: ignore[index]
    assert item["provenance"] == f"connector:{a}" and item["untrusted"] is True
    g = await p.call("events_recent", {}, call_context(guest(scopes=frozenset({"mcp"}))))
    assert g.is_error
    ro = await p.call("events_recent", {}, call_context(principal(
        scopes=frozenset({"notes:read"}))))
    assert ro.is_error and ro.structured["error"]["code"] == "insufficient_scope"  # type: ignore[index]


async def test_event_schema_follows_approved_update(mod: ConnectorModule) -> None:
    iid = await _svc(mod)
    strict = {"type": "object", "required": ["n"]}
    assert (await mod.events.ingest(iid, [{"type": "note.new", "data": {}}])).accepted == 1
    prop = await mod.registry.propose_update("ev", to_digest="sha256:" + "b" * 64,
                                             manifest=manifest(
                                                 "ev", instances="multiple", run=SVC,
                                                 events=[{"type": "note.new",
                                                          "schema": strict}]))
    assert prop is not None
    await mod.registry.decide_update(prop.id, approve=True)
    rep = await mod.events.ingest(iid, [{"type": "note.new", "data": {}}])
    assert rep.accepted == 0 and rep.rejected == {"schema": 1}


async def test_slow_bridge_does_not_delay_others(mod: ConnectorModule) -> None:
    """Major C3-critic #5: each running service instance has its own poller."""
    import asyncio

    a, b = await _svc(mod, "ev_a"), await _svc(mod, "ev_b")

    class Bridge:
        async def poll(self, instance_id: str, after: str | None) -> tuple[list[Any], str]:
            if instance_id == a:
                await asyncio.sleep(3600)  # holds its long poll
            return [{"type": "note.new", "data": {"n": 1}}], "c1"

    mod.bridge.bridge = Bridge()
    mod.bridge.poll_timeout_s = 3600
    runner = asyncio.get_running_loop().create_task(mod.bridge.run(interval_s=0.01))
    try:
        for _ in range(100):
            if await mod.events.recent(upstream_id=b):
                break
            await asyncio.sleep(0.01)
        assert await mod.events.recent(upstream_id=b)  # within about 1 s
        assert set(mod.bridge._pollers) == {a, b}
    finally:
        runner.cancel()
        await mod.bridge.stop()
    assert mod.bridge._pollers == {}
