"""Postgres stores against migration 0003 (needs SELFMCP_TEST_DATABASE_URL)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from selfmcp_connectors_test_support import PASTE, FakeOrchestrator, manifest, trust_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import FrozenClock
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.module import build_module, sql_stores

pytestmark = [pytest.mark.m2a, pytest.mark.integration]


async def test_sql_lifecycle_events_rules(db_engine: AsyncEngine, tmp_path: Path) -> None:
    key = ServerKey(tmp_path / "k")
    clock = FrozenClock()
    store, evs = sql_stores(lambda: db_engine, key)
    mod = build_module(store=store, event_store=evs, cipher=key, signer=key,
                       secrets_file=tmp_path / "s.bin", base_url="https://h.test",
                       derive_trust=trust_of, orchestrator=FakeOrchestrator(), clock=clock)
    m = manifest("ev", instances="multiple", run={"mode": "service",
                                                  "limits": {"memory_mb": 64}},
                 events=[{"type": "msg.in", "sensitive": True}, {"type": "n.new"}])
    a = await mod.registry.install(m, origin=PASTE, namespace="ev_a")
    b = await mod.registry.add_instance("ev", namespace="ev_b", title="Work")
    assert a.state == "running" and b.title == "Work" and b.trust == "community"
    assert [i.ns for i in await mod.registry.instances(connector_id="ev")] == ["ev_a", "ev_b"]
    await mod.rules.add(a.id, "msg.in")
    assert len(await store.rules(upstream_id=a.id)) == 1
    rep = await mod.events.ingest(a.id, [{"type": "msg.in", "data": {"preview": "secret talk"}},
                                         {"type": "n.new", "data": {"k": 1}}])
    assert rep.accepted == 2
    async with db_engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT sensitive, data_json, data_ciphertext IS NOT NULL FROM connector_event "
            "WHERE upstream_id = :u ORDER BY sensitive"), {"u": a.id})).all()
    assert rows[0][0] is False and rows[0][1] == {"k": 1}
    assert rows[1][0] is True and rows[1][1] is None and rows[1][2] is True  # encrypted
    got = await mod.events.recent(upstream_id=a.id, type="msg.in")
    assert got[0].data["preview"] == "secret talk"
    assert await evs.drop_oldest(a.id, max_rows=1, max_bytes=10**9) == 1
    assert await evs.purge_expired(clock.now() + timedelta(days=8)) == 1
    prop = await mod.registry.propose_update("ev", to_digest="sha256:new")
    assert prop is not None
    await mod.registry.decide_update(prop.id, approve=True)
    conn_rec = await mod.registry.connector("ev")
    assert conn_rec is not None and conn_rec.artifact_digest == "sha256:new"
    await mod.registry.remove(b.id)
    assert (await mod.registry.instance(b.id)).state == "removed"  # type: ignore[union-attr]
    assert any(r.action == "instance.removed" for r in await store.audit_rows())
