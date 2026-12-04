"""Maintenance flag and update history against Postgres (needs SELFMCP_TEST_DATABASE_URL):
the exact SQL the updater runs through psql is read by the app's guard."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.contracts.updater import Maintenance, UpdateRun, advance
from selfmcp_core.db import migrate
from selfmcp_core.db.engine import create_engine, session_factory
from selfmcp_core.settings import Settings
from selfmcp_server.ops.update.history import recent, record
from selfmcp_server.ops.update.maintenance import MaintenanceGuard

pytestmark = [pytest.mark.integration, pytest.mark.m6]


@pytest.fixture
def db_settings():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_upd_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    s = Settings(database_url=base.rsplit("/", 1)[0] + "/" + name)  # type: ignore[arg-type]
    migrate.upgrade(s)
    try:
        yield s
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def psql_like(s: Settings, m: Maintenance) -> None:
    """What ComposeStack.set_maintenance sends (psql variables become parameters)."""
    import psycopg

    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO settings (key, value_json, updated_at) VALUES (%s, "
                   "CAST(%s AS jsonb), now()) ON CONFLICT (key) DO UPDATE SET value_json = "
                   "EXCLUDED.value_json, updated_at = now()",
                   ("maintenance", json.dumps(m.to_json(), sort_keys=True)))


async def test_guard_reads_what_the_updater_writes(db_settings):
    engine = create_engine(db_settings)
    sf = session_factory(engine)
    try:
        g = MaintenanceGuard(lambda: sf, ttl_s=0)
        assert await g.tool_error() is None  # no row: not in maintenance
        psql_like(db_settings, Maintenance(on=True, reason="update",
                                           since=datetime.now(UTC)))
        err = await g.tool_error()
        assert err is not None and err["retryable"] is True
        psql_like(db_settings, Maintenance(on=False))
        assert await g.tool_error() is None
        await g.set(Maintenance(on=True, reason="restore"))
        assert (await g.current()).reason == "restore"
        cached = MaintenanceGuard(lambda: sf, ttl_s=3600)
        assert (await cached.current()).on
        psql_like(db_settings, Maintenance(on=False))
        assert (await cached.current()).on  # cached for ttl_s
    finally:
        await engine.dispose()


async def test_history_record_is_idempotent_and_scrubbed(db_settings):
    engine = create_engine(db_settings)
    sf = session_factory(engine)
    now = datetime.now(UTC)
    run = UpdateRun(id="upd_" + uuid.uuid4().hex[:8], from_version="0.1.0", from_seq=1,
                    from_images={}, from_head="0009_x", to_version="0.2.0", to_seq=2,
                    to_images={}, to_head="0010_x", started_at=now,
                    steps=(("maintenance", now),))
    for p in ("snapshot", "pull", "migrate", "up", "health"):
        run = advance(run, p, now)  # type: ignore[arg-type]
    run = advance(run, "rollback", now + timedelta(seconds=5), error="health check failed")
    run = advance(run, "rolled_back", now + timedelta(seconds=9))
    d = {"id": run.id, "from_version": run.from_version, "to_version": run.to_version,
         "to_seq": run.to_seq, "outcome": run.phase, "failed_phase": run.failed_phase,
         "started_at": run.started_at.isoformat(),
         "finished_at": run.finished_at.isoformat() if run.finished_at else None,
         "error": run.error, "steps": [[p, t.isoformat()] for p, t in run.steps]}
    try:
        assert await record(sf, d) == run.id
        assert await record(sf, d) == run.id  # the updater may send it twice
        rows = await recent(sf)
        assert len(rows) == 1 and rows[0].outcome == "rolled_back"
        assert rows[0].failed_phase == "health" and len(rows[0].steps_json) == 8
        with pytest.raises(ValueError):
            await record(sf, {**d, "outcome": "maybe"})
        # ADR 0082: one Inbox notice per run that did not apply, none for a done run
        from sqlalchemy import select

        from selfmcp_core.db.models.panel import InboxItemRow
        async with sf() as s:
            notes = (await s.execute(select(InboxItemRow).where(
                InboxItemRow.dedupe_key == f"update:{run.id}"))).scalars().all()
        assert [(n.topic, n.kind) for n in notes] == [("update.rolled_back", "notice")]
        assert notes[0].body_json["failed_phase"] == "health"
        assert "error" not in notes[0].body_json
        done_id = "upd_" + uuid.uuid4().hex[:8]
        await record(sf, {**d, "id": done_id, "outcome": "done", "failed_phase": None})
        async with sf() as s:
            assert (await s.execute(select(InboxItemRow.id).where(
                InboxItemRow.dedupe_key == f"update:{done_id}"))).first() is None
    finally:
        await engine.dispose()
