"""The panel's two SQL adapters against real Postgres (skipped without
SELFMCP_TEST_DATABASE_URL): Web Push subscriptions and the Activity source."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from selfmcp_core.contracts import CallRecord
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.calllog.writer import PgCallLog
from selfmcp_server.panel.adapters import SqlActivity
from selfmcp_server.panel.push import MAX_FAILURES, PushService, SqlPushStore, Vapid

from .conftest import PushWire, push_subscription

pytestmark = [pytest.mark.integration, pytest.mark.m3, pytest.mark.panel]


async def owner_row(db_engine) -> uuid.UUID:
    oid = uuid.uuid4()
    async with db_engine.begin() as conn:
        await conn.execute(text("INSERT INTO owner (id, login, pw_hash) VALUES (:i, :l, :p)"),
                           {"i": oid, "l": f"owner-{oid.hex[:8]}", "p": "x"})
    return oid


async def test_push_subscriptions_in_postgres(db_engine, tmp_path) -> None:
    oid = await owner_row(db_engine)
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    store = SqlPushStore(lambda: sessions)
    key = ServerKey(tmp_path / "server.key")
    wire = PushWire()
    svc = PushService(store, key, Vapid.load_or_create(tmp_path / "vapid.bin", key),
                      subject="https://hub.example.test", transport=wire)
    sub, _, _ = push_subscription()
    first = await svc.subscribe(oid, sub, label="QzBrowser")
    again = await svc.subscribe(oid, sub, label="QzBrowser 2")  # same endpoint: one row
    assert again.id == first.id and again.label == "QzBrowser 2"
    mine = [s for s in await store.active() if s.owner_id == oid]
    assert [s.id for s in mine] == [first.id] and mine[0].created_at.tzinfo is not None
    # the keys are sealed at rest
    async with db_engine.connect() as conn:
        raw = (await conn.execute(text(
            "SELECT keys_sealed FROM push_subscription WHERE id = :i"),
            {"i": first.id})).scalar_one()
    assert sub["keys"]["auth"].encode() not in bytes(raw)
    (res,) = await svc.send("QzTitle", "https://hub.example.test/panel/", only=first.id)
    assert res.ok and (await store.get(first.id)).last_ok_at is not None
    wire.status = 500
    for _ in range(MAX_FAILURES):
        await svc.send("QzTitle", "https://hub.example.test/panel/", only=first.id)
    gone = await store.get(first.id)
    assert gone.revoked_at is not None and gone.failures == MAX_FAILURES
    assert first.id not in [s.id for s in await store.active()]
    # subscribing again revives the row; revoke is idempotent
    back = await svc.subscribe(oid, sub)
    assert back.id == first.id and back.failures == 0 and back.revoked_at is None
    assert await svc.unsubscribe(first.id) and not await svc.unsubscribe(first.id)
    assert await store.get(uuid.uuid4()) is None
    assert not await store.revoke(uuid.uuid4(), datetime.now(UTC))


async def test_activity_in_postgres(db_engine) -> None:
    tag = uuid.uuid4().hex[:8]
    log = PgCallLog(lambda: db_engine)
    now = datetime.now(UTC)
    conn_id, dev = uuid.uuid4(), uuid.uuid4()

    def rec(i: int, status: str = "ok", **kw) -> CallRecord:
        return CallRecord(
            ts=now - timedelta(seconds=i), call_id=f"c_{tag}_{i}",
            client_connection_id=conn_id, client_family="claude-code",
            client_mode="compact", protocol_version="2025-06-18", tool=f"qz_{tag}_{i}",
            upstream="qzsvc", tier="search", via="call_tool", args_hash=b"\1" * 32,
            args_size=2, duration_ms=10 + i, status=status,  # type: ignore[arg-type]
            device_id=dev, **kw)

    await log.record(rec(0))
    await log.record(rec(1, "error", error_code="upstream_error"))
    await log.record(rec(2, "pending_confirmation", draft_id="d_qz1"))
    await log.record(rec(3, eval_run_id=f"eval-{tag}"))  # eval runs are not activity
    assert await log.flush() == 4
    src = SqlActivity(lambda: db_engine)
    rows = [r for r in await src.recent(limit=200) if tag in r.tool]
    assert [r.tool for r in rows] == [f"qz_{tag}_{i}" for i in range(3)]
    assert rows[0].connection_id == conn_id and rows[0].device_id == dev
    assert rows[1].error_code == "upstream_error" and rows[2].draft_id == "d_qz1"
    assert rows[1].duration_ms == 11 and rows[0].ts.tzinfo is not None
    older = [r for r in await src.recent(limit=200, before=rows[0].ts) if tag in r.tool]
    assert [r.tool for r in older] == [f"qz_{tag}_1", f"qz_{tag}_2"]
    assert len(await src.recent(limit=1)) == 1
    stats = await src.stats(now - timedelta(minutes=5))
    assert stats.total >= 3
    assert f"qz_{tag}_3" not in {r["tool"] for r in stats.top_tools}
    assert any(e["error_code"] == "upstream_error" for e in stats.errors)
    assert any(f["client_family"] == "claude-code" for f in stats.by_family)
