"""Statistics inputs from real tables, and the daily report rows (ADR 0075)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.contracts.stats import build_heartbeat, build_payload
from selfmcp_core.db.engine import create_engine
from selfmcp_core.settings import Settings
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST, collect, collect_heartbeat
from selfmcp_server.modules.telemetry.reporter import LastBeat
from selfmcp_server.modules.telemetry.store import PgBeatStore, PgReportStore

pytestmark = [pytest.mark.m6, pytest.mark.integration]


@pytest.fixture
async def engine() -> AsyncIterator[tuple[AsyncEngine, str]]:
    from selfmcp_core.db import migrate
    from selfmcp_core.testing.plugin import _admin_url

    base = Settings(database_url=_admin_url()).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_test_tel_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        eng = create_engine(Settings(database_url=url))  # type: ignore[arg-type]
        yield eng, url
        await eng.dispose()
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _call(conn: psycopg.Connection[object], i: int, status: str, *, fixes: list[str] | None
          = None, eval_run: str | None = None, ts: datetime | None = None) -> None:
    conn.execute(
        "INSERT INTO tool_call (id, call_id, client_family, client_mode, protocol_version, "
        "tool, tier, via, args_hash, args_size, duration_ms, status, normalize_fixes, "
        "eval_run_id, ts, write_key) VALUES (%s, %s, 'claude-code', 'compact', 'x', "
        "'secret_tool_name', 'pinned', 'direct', '\\x00', 1, 1, %s, %s, %s, %s, %s)",
        (i, f"c{i}", status, fixes or [], eval_run, ts or datetime.now(UTC), uuid.uuid4()))


async def test_collect_counts_and_buckets(engine: tuple[AsyncEngine, str]) -> None:
    eng, url = engine
    now = datetime.now(UTC)
    with psycopg.connect(url) as conn:
        for fam, n in (("claude-code", 3), ("codex", 1), ("some-new-app", 2)):
            for _ in range(n):
                conn.execute("INSERT INTO client_connection (label, family, mode) VALUES "
                             "('l', %s, 'compact')", (fam,))
        conn.execute("INSERT INTO client_connection (label, family, mode, revoked_at) VALUES "
                     "('gone', 'codex', 'compact', now())")
        _call(conn, 1, "error")
        _call(conn, 2, "hallucinated")
        _call(conn, 3, "ok", fixes=["strip_prefix"])
        _call(conn, 4, "error", eval_run="eval-1")  # eval runs never count
        _call(conn, 5, "error", ts=now - timedelta(days=3))  # older than a day
        for cid in ("fetch", "telegram", "acme-private"):
            conn.execute("INSERT INTO connector (id, trust, source_kind, manifest_json, "
                         "manifest_hash, catalog_id) VALUES (%s, 'catalog', 'catalog', "
                         "'{}', 'h', %s)", (f"con_{cid}", cid))
    inp = await collect(eng, mode="local", registered=["selfmcp_server.modules.notes"],
                        now=now, host_os="darwin")
    assert inp.clients_by_family == {"claude-code": 3, "codex": 1, "other": 2}
    assert inp.errors_by_kind == {"error": 1, "hallucinated": 1}
    assert inp.health["auto_fixes"] == 1 and inp.health["hallucinated_calls"] == 1
    assert sorted(inp.modules_on) == ["notes", "telegram"]
    body = build_payload(inp, ALLOW_LIST, "a" * 32).to_bytes().decode()
    assert json.loads(body)["os_bucket"] == "macos"
    assert json.loads(body)["catalog_ids_allow_listed"] == ["fetch"]
    assert "acme-private" not in body and "secret_tool_name" not in body


async def test_report_store_keeps_exact_bytes(engine: tuple[AsyncEngine, str]) -> None:
    eng, _ = engine
    store = PgReportStore(eng)
    day = date(2026, 12, 4)
    await store.put(day, b'{"a":1}')
    await store.put(day, b'{"b":2}')  # the first payload of the day stays
    await store.mark(day, "failed", sent_at=None)
    await store.mark(day, "sent", sent_at=datetime.now(UTC))
    got = await store.get(day)
    assert got is not None and got.payload == b'{"a":1}'
    assert got.status == "sent" and got.attempts == 2
    assert (await store.last()) == got


async def test_report_store_lock_is_held_by_one_sender(
        engine: tuple[AsyncEngine, str]) -> None:
    """The advisory lock spans processes: a second store (another worker) is refused
    while the first holds it, and gets it after (ADR 0080 #6)."""
    from selfmcp_core.db.engine import create_engine as make

    eng, url = engine
    other = make(Settings(database_url=url))  # type: ignore[arg-type]
    try:
        a, b = PgReportStore(eng), PgReportStore(other)
        async with a.exclusive() as first:
            assert first is True
            async with b.exclusive() as second:
                assert second is False
        async with b.exclusive() as again:
            assert again is True
    finally:
        await other.dispose()


async def test_heartbeat_counts_the_last_hour(engine: tuple[AsyncEngine, str]) -> None:
    """ADR 0105: clients used in the last hour (revoked and eval excluded), their
    families, calls of the last hour and connectors installed; nothing else."""
    eng, url = engine
    now = datetime.now(UTC)
    with psycopg.connect(url) as conn:
        for fam, used in (("claude-code", now), ("claude-code", now - timedelta(minutes=5)),
                          ("brand-new-app", now), ("codex", now - timedelta(hours=3))):
            conn.execute("INSERT INTO client_connection (label, family, mode, last_used_at) "
                         "VALUES ('my laptop', %s, 'compact', %s)", (fam, used))
        conn.execute("INSERT INTO client_connection (label, family, mode, last_used_at, "
                     "revoked_at) VALUES ('x', 'codex', 'compact', now(), now())")
        conn.execute("INSERT INTO client_connection (label, family, mode, last_used_at, "
                     "eval_run_id) VALUES ('x', 'codex', 'compact', now(), 'eval-1')")
        for i in range(12):
            _call(conn, 100 + i, "ok")
        _call(conn, 200, "ok", eval_run="eval-1")
        _call(conn, 201, "ok", ts=now - timedelta(hours=2))
        for cid in ("fetch", "acme-private"):
            conn.execute("INSERT INTO connector (id, trust, source_kind, manifest_json, "
                         "manifest_hash, catalog_id) VALUES (%s, 'catalog', 'catalog', "
                         "'{}', 'h', %s)", (f"con_{cid}", cid))
    inp = await collect_heartbeat(eng, mode="local", now=now)
    assert (inp.active_clients, inp.calls, inp.connectors) == (3, 12, 2)
    assert list(inp.families_used) == ["claude-code", "other"]
    body = build_heartbeat(inp, "b" * 32).to_bytes().decode()
    assert json.loads(body) == {
        "active_clients": "2-3", "calls": "11-100", "client_families": ["claude-code",
                                                                       "other"],
        "connectors": "1-2", "install_id": "b" * 32, "mode": "local",
        "version": json.loads(body)["version"]}
    for leak in ("my laptop", "brand-new-app", "acme-private", "secret_tool_name"):
        assert leak not in body


async def test_beat_store_keeps_the_id_and_the_last_bytes(
        engine: tuple[AsyncEngine, str]) -> None:
    eng, _ = engine
    a, b = PgBeatStore(eng), PgBeatStore(eng)
    first = await a.install_id()
    assert await b.install_id() == first  # one id per server, every process
    assert await a.last() is None
    at = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    await a.record(LastBeat(at, b'{"x":1}', 204))
    assert await b.last() == LastBeat(at, b'{"x":1}', 204)
    new = await a.rotate()
    assert new != first and await b.install_id() == new
