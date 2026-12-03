"""0003 is expand-only: M1 rows survive with safe defaults (needs SELFMCP_TEST_DATABASE_URL)."""

import os
import uuid

import pytest

from selfmcp_core.db import migrate
from selfmcp_core.settings import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
def m1_db_url():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_m2a_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.rsplit("/", 1)[0] + "/" + name
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_upgrade_from_m1_keeps_rows(m1_db_url):
    import psycopg

    s = Settings(database_url=m1_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s, "0002_procrastinate")
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO client_connection (label, family, mode) "
                   "VALUES ('m1', 'codex', 'compact')")
        db.execute("INSERT INTO upstream (id, ns, kind) VALUES ('u_rf', 'rf', 'remote')")
        db.execute(
            "INSERT INTO tool_call (call_id, client_family, client_mode, protocol_version,"
            " tool, tier, via, args_hash, args_size, duration_ms, status) VALUES"
            " ('c_1', 'codex', 'compact', 'v', 'rf__x', 'catalog', 'call_tool', '\\x00',"
            " 0, 1, 'ok')")
    migrate.upgrade(s)
    migrate.check(s)
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        assert db.execute("SELECT principal_id, client_verified FROM client_connection"
                          ).fetchone() == ("owner", False)
        assert db.execute("SELECT principal_id, client_verified FROM tool_call").fetchone() \
            == (None, False)
        assert db.execute("SELECT connector_id, notify_enabled, notify_previews FROM upstream"
                          ).fetchone() == (None, False, False)
        # instance-bound rules and events reference the instance row
        db.execute("INSERT INTO connector (id, trust, source_kind, manifest_json, manifest_hash)"
                   " VALUES ('rf', 'community', 'remote', '{}', 'h')")
        db.execute("UPDATE upstream SET connector_id = 'rf', kind = 'connector'")
        db.execute("INSERT INTO notification_rule (upstream_id, event_type) "
                   "VALUES ('u_rf', 'x.y')")
        assert db.execute("SELECT sinks FROM notification_rule").fetchone() == (["log"],)
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            db.execute("INSERT INTO connector_event (id, upstream_id, type, expires_at) "
                       "VALUES ('e1', 'u_nope', 't', now())")


def test_device_names_unique_per_principal_while_live(m1_db_url):
    import psycopg

    s = Settings(database_url=m1_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s)
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        ins = ("INSERT INTO device (principal_id, name, kind, approved_by) "
               "VALUES ('owner', %s, 'computer', 'cli')")
        db.execute(ins, ("Laptop",))
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute(ins, ("laptop",))
        db.execute("UPDATE device SET revoked_at = now()")
        db.execute(ins, ("laptop",))  # a revoked name can be reused
