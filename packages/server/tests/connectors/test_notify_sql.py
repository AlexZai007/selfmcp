"""Sink settings on the Postgres store (needs SELFMCP_TEST_DATABASE_URL)."""

from __future__ import annotations

from pathlib import Path

import pytest
from selfmcp_connectors_test_support import PASTE, FakeOrchestrator, manifest, trust_of
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import FrozenClock
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors import notify
from selfmcp_server.connectors.module import build_module, sql_stores

pytestmark = [pytest.mark.m2b, pytest.mark.integration]


async def test_sink_settings_persist_and_gate_delivery(db_engine: AsyncEngine,
                                                       tmp_path: Path) -> None:
    key, orch = ServerKey(tmp_path / "k"), FakeOrchestrator()
    store, evs = sql_stores(lambda: db_engine, key)
    mod = build_module(store=store, event_store=evs, cipher=key, signer=key,
                       secrets_file=tmp_path / "s.bin", base_url="https://h.test",
                       derive_trust=trust_of, orchestrator=orch, clock=FrozenClock())
    svc = notify.attach(mod, caller=orch)
    inst = await mod.registry.install(manifest("pager", provides=["notify"]), origin=PASTE)
    assert [d.sink for d in await svc.draft_created("d_1", preview="body")] == ["log"]
    await svc.enable(inst.id, accept_warning=True)
    fresh = await store.get_instance(inst.id)
    assert fresh is not None and fresh.notify_enabled and not fresh.notify_previews
    got = {d.sink: d for d in await svc.draft_created("d_1", preview="body")}
    assert inst.id in got and not got[inst.id].with_preview  # no runner behind the fake
    await svc.set_previews(inst.id, True)
    assert (await svc.options())[0]["previews"] is True
    await svc.disable(inst.id)
    fresh = await store.get_instance(inst.id)
    assert fresh is not None and not fresh.notify_enabled and not fresh.notify_previews
    actions = [r.action for r in await store.audit_rows(upstream_id=inst.id)]
    assert [a for a in actions if a.startswith("notify.")] == [
        "notify.enabled", "notify.previews", "notify.disabled"]
