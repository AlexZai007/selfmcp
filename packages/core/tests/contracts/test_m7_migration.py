"""0011 is expand-only, keeps M6 rows and every table has an export policy (needs
SELFMCP_TEST_DATABASE_URL)."""

import os
import uuid

import pytest

from selfmcp_core.contracts import bundle
from selfmcp_core.contracts import spaces as sp
from selfmcp_core.db import expand_only, migrate
from selfmcp_core.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.m7]


def test_0011_is_expand_only():
    assert [v for v in expand_only.check_after("0010_m6_ops_history")
            if v.revision == "0011_m7_spaces"] == []


@pytest.fixture
def fresh_db_url():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_m7_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.rsplit("/", 1)[0] + "/" + name
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_upgrade_from_m6_keeps_rows_and_adds_spaces(fresh_db_url):
    import psycopg

    s = Settings(database_url=fresh_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s, "0010_m6_ops_history")
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO backup_run (id, kind) VALUES ('bkp_1', 'backup')")
    migrate.upgrade(s)
    migrate.check(s)
    token = sp.new_link_token()
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        assert db.execute("SELECT count(*) FROM backup_run").fetchone() == (1,)
        sid = db.execute("INSERT INTO space (title) VALUES ('Project X') RETURNING id"
                         ).fetchone()[0]
        db.execute("INSERT INTO space_item (space_id, kind, ref) VALUES (%s, 'notes', "
                   "'ProjectX/')", (sid,))
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute("INSERT INTO space_item (space_id, kind, ref) VALUES (%s, 'notes', "
                       "'ProjectX/')", (sid,))
        lid = db.execute(
            "INSERT INTO share_link (space_id, token_hash, label, expires_at) VALUES "
            "(%s, %s, 'team', now() + interval '30 days') RETURNING id",
            (sid, sp.token_hash(token))).fetchone()[0]
        assert db.execute("SELECT require_login, perms_json, allowed_emails FROM share_link"
                          ).fetchone() == (True, {}, [])
        gid = db.execute("INSERT INTO guest (link_id) VALUES (%s) RETURNING id",
                         (lid,)).fetchone()[0]
        db.execute("INSERT INTO guest_token (hash, kind, link_id, guest_id, family_id, "
                   "expires_at) VALUES ('\\x01', 'access', %s, %s, gen_random_uuid(), now())",
                   (lid, gid))
        db.execute("INSERT INTO space_message (space_id, author_kind, author_id, "
                   "author_label, text) VALUES (%s, 'guest', %s, 'guest', 'hi')",
                   (sid, f"guest:{gid}"))
        db.execute("INSERT INTO note_provenance (path, space_id, principal_id, first_commit, "
                   "last_commit) VALUES ('ProjectX/a.md', %s, %s, 'c1', 'c1')",
                   (sid, f"guest:{gid}"))
        cols = {r[0] for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='tool_call'")}
        assert {"space_id", "link_id"} <= cols
        tables = [r[0] for r in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
        stored = b"".join(bytes(r[0]) for r in db.execute("SELECT token_hash FROM share_link"))
    assert token.encode() not in stored
    assert bundle.unclassified(tables) == []
    assert set(sp.M7_TABLES) <= set(tables)
