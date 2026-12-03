"""0005 is expand-only: M2 rows survive with safe defaults (needs SELFMCP_TEST_DATABASE_URL)."""

import os
import uuid

import pytest

from selfmcp_core.db import migrate
from selfmcp_core.settings import Settings

pytestmark = [pytest.mark.integration, pytest.mark.m3]


@pytest.fixture
def m2_db_url():
    import psycopg

    url = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_m3_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield base.rsplit("/", 1)[0] + "/" + name
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_upgrade_from_m2_keeps_rows(m2_db_url):
    import psycopg

    s = Settings(database_url=m2_db_url)  # type: ignore[arg-type]
    migrate.upgrade(s, "0004_m2a_device_name_unique")
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        db.execute("INSERT INTO client_connection (label, family, mode) "
                   "VALUES ('m2', 'codex', 'compact')")
        db.execute("INSERT INTO upstream (id, ns, kind) VALUES ('u_rf', 'rf', 'remote')")
        db.execute("INSERT INTO tool_catalog (upstream_id, name, exposed_name, def_hash) "
                   "VALUES ('u_rf', 'send', 'rf__send', 'h')")
        db.execute("INSERT INTO outbox (id, catalog_id, args_ciphertext, idempotency_key,"
                   " expires_at) SELECT 'd_old', id, '\\x00', 'k1', now() FROM tool_catalog")
    migrate.upgrade(s)
    migrate.check(s)
    with psycopg.connect(s.libpq_conninfo(), autocommit=True) as db:
        assert db.execute(
            "SELECT principal_id, key_id, tainted, attempts, upstream_id, approval_id,"
            " expired_notified_at FROM outbox").fetchone() == (
                "owner", "outbox.key", False, 0, None, None, None)
        assert db.execute("SELECT sensitive_output FROM tool_catalog").fetchone() == (False,)
        assert db.execute("SELECT taint_reason, preset FROM client_connection"
                          ).fetchone() == (None, None)

        # vault_meta is a single row
        db.execute("INSERT INTO vault_meta (id) VALUES (1)")
        assert db.execute("SELECT relock_after_s, max_unlock_s FROM vault_meta").fetchone() \
            == (7 * 86400, 30 * 86400)
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute("INSERT INTO vault_meta (id) VALUES (2)")

        db.execute("INSERT INTO vault_item (id, type, class, title, wrapped_key, ciphertext)"
                   " VALUES ('v_1', 'token', 'service', 't', '\\x01', '\\x02')")
        assert db.execute("SELECT core_created, origin, version FROM vault_item"
                          ).fetchone() == (False, "manual", 1)
        db.execute("INSERT INTO vault_slot (upstream_id, slot, direction, item_id)"
                   " VALUES ('u_not_yet', 'token', 'input', 'v_1')")  # no FK to upstream
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            db.execute("INSERT INTO vault_slot (upstream_id, slot, direction, item_id)"
                       " VALUES ('u_rf', 's', 'output', 'v_missing')")

        # one pending Inbox item per dedupe key; a decided one frees the key
        ins = ("INSERT INTO inbox_item (id, kind, topic, upstream_id, dedupe_key)"
               " VALUES (%s, 'question', 'upstream.question', 'u_rf', 'call-1')")
        db.execute(ins, ("q_1",))
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute(ins, ("q_2",))
        db.execute("UPDATE inbox_item SET status = 'answered'")
        db.execute(ins, ("q_2",))
        db.execute("INSERT INTO inbox_item (id, kind, topic) VALUES"
                   " ('n_1', 'notice', 'vault.locked'), ('n_2', 'notice', 'vault.locked')")

        # approvals: plain row with defaults; single use is a compare-and-set on used_at
        db.execute("INSERT INTO approval (id, action, target, nonce, challenge, expires_at)"
                   " VALUES ('ch_1', 'draft.approve', 'd_old', '\\x01', '\\x02', now())")
        assert db.execute("UPDATE approval SET used_at = now() WHERE id = 'ch_1'"
                          " AND used_at IS NULL").rowcount == 1
        assert db.execute("UPDATE approval SET used_at = now() WHERE id = 'ch_1'"
                          " AND used_at IS NULL").rowcount == 0

        # owner-bound tables reference the owner
        for sql in (
            "INSERT INTO passkey (owner_id, credential_id, public_key, label)"
            " VALUES (gen_random_uuid(), '\\x01', '\\x02', 'Phone')",
            "INSERT INTO panel_session (id_hash, owner_id, method, csrf_secret, expires_at)"
            " VALUES ('\\x01', gen_random_uuid(), 'passkey', '\\x02', now())",
            "INSERT INTO connection_network (connection_id, network)"
            " VALUES (gen_random_uuid(), 'net-a')",
        ):
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                db.execute(sql)
        db.execute("INSERT INTO connection_network (connection_id, network)"
                   " SELECT id, 'net-a' FROM client_connection")
        with pytest.raises(psycopg.errors.UniqueViolation):
            db.execute("INSERT INTO connection_network (connection_id, network)"
                       " SELECT id, 'net-a' FROM client_connection")
