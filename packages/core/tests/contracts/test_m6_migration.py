"""0010 is expand-only and every real table has an export policy (needs
SELFMCP_TEST_DATABASE_URL)."""

import os
import uuid

import pytest

from selfmcp_core.contracts import bundle
from selfmcp_core.db import migrate
from selfmcp_core.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.m6]


@pytest.fixture
def fresh_db_url():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_m6_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.rsplit("/", 1)[0] + "/" + name
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_upgrade_from_m5_keeps_rows_and_adds_history(fresh_db_url):
    import psycopg

    s = Settings(database_url=fresh_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s, "0009_m5_tool_call_write_key")
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO settings (key, value_json) VALUES ('k', '1')")
    migrate.upgrade(s)
    migrate.check(s)
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        assert db.execute("SELECT value_json FROM settings WHERE key='k'").fetchone() == (1,)
        db.execute("INSERT INTO update_run (id, from_version, to_version, to_seq, outcome,"
                   " started_at, finished_at) VALUES ('upd_1', '0.1.0', '0.2.0', 2, 'done',"
                   " now(), now())")
        db.execute("INSERT INTO backup_run (id, kind) VALUES ('bkp_1', 'backup')")
        db.execute("INSERT INTO stats_report (day, payload_json) VALUES ('2026-01-01', '{}')")
        assert db.execute("SELECT steps_json FROM update_run").fetchone() == ([],)
        assert db.execute("SELECT state, sources FROM backup_run").fetchone() == (
            "running", [])
        assert db.execute("SELECT status, attempts FROM stats_report").fetchone() == (
            "pending", 0)
        tables = [r[0] for r in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    assert bundle.unclassified(tables) == []
    assert {"update_run", "backup_run", "stats_report"} <= set(tables)
