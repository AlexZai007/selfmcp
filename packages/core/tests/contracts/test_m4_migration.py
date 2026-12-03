"""0007 is expand-only: M3 rows survive with safe defaults (needs SELFMCP_TEST_DATABASE_URL)."""

import os
import uuid

import pytest

from selfmcp_core.db import migrate
from selfmcp_core.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.m4]


@pytest.fixture
def m3_db_url():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_m4_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.rsplit("/", 1)[0] + "/" + name
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_upgrade_from_m3_keeps_rows(m3_db_url):
    import psycopg

    s = Settings(database_url=m3_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s, "0006_m3_auth_code_upstream_allow")
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO upstream (id, ns, kind) VALUES ('u_m3', 'm3', 'connector')")
        db.execute("INSERT INTO tool_catalog (upstream_id, name, exposed_name, def_hash,"
                   " tags_en) VALUES ('u_m3', 'search', 'm3__search', 'h', '{find}')")
    migrate.upgrade(s)
    migrate.check(s)
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        assert db.execute(
            "SELECT tags_en, tags_source, tags_reviewed, effect_proposed, embedding_model"
            " FROM tool_catalog").fetchone() == (["find"], "offline", False, None, None)
        assert db.execute("SELECT summary_words, summary_source FROM upstream").fetchone() \
            == ([], None)

        # registry entries go with their snapshot; identifiers are searchable
        db.execute("INSERT INTO registry_snapshot (id) VALUES ('rs_1')")
        db.execute("INSERT INTO registry_entry (snapshot_id, registry_name, version,"
                   " identifiers, doc_sha256, server_json) VALUES ('rs_1', 'io.github.a/b',"
                   " '1.0.0', '{npm:@a/b}', 'h', '{}')")
        assert db.execute("SELECT registry_name FROM registry_entry"
                          " WHERE identifiers @> '{npm:@a/b}'").fetchone() == ("io.github.a/b",)
        assert db.execute("SELECT state, entry_count FROM registry_snapshot").fetchone() == (
            "running", 0)
        db.execute("DELETE FROM registry_snapshot WHERE id = 'rs_1'")
        assert db.execute("SELECT count(*) FROM registry_entry").fetchone() == (0,)

        db.execute("INSERT INTO file (id, mime, size, sha256, path) VALUES"
                   " ('f_1', 'text/plain', 3, 'h', 'files/2026/f_1')")
        assert db.execute("SELECT saved, principal_id, expires_at FROM file").fetchone() == (
            False, "owner", None)

        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            db.execute("INSERT INTO scaffold_test_run (name) VALUES ('missing')")
        db.execute("INSERT INTO scaffold_project (name, language) VALUES ('wx', 'python')")
        db.execute("INSERT INTO scaffold_test_run (name) VALUES ('wx')")
        assert db.execute("SELECT status FROM scaffold_test_run").fetchone() == ("running",)

        db.execute("INSERT INTO catalog_annotation (id, upstream_id, principal_id)"
                   " VALUES ('an_1', 'u_gone', 'owner')")  # no FK: history outlives it
        db.execute("INSERT INTO oci_registry_allow (host) VALUES ('quay.io')")
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute("INSERT INTO oci_registry_allow (host) VALUES ('quay.io')")
