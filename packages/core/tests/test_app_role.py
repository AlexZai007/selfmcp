"""The app's own database role (ADR 0070): data privileges only, never a superuser, no
access to vaultd's tables, read-only on the migration marker; the run-time partition
function works without CREATE. Throwaway role in the session's test database."""

import secrets

import pytest

from selfmcp_core.db import roles

pytestmark = [pytest.mark.integration]


@pytest.fixture
def app_role(migrated_db_url):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    name, pw = f"t_app_{secrets.token_hex(4)}", secrets.token_hex(16)
    yield name, pw, make_conninfo(migrated_db_url, user=name, password=pw)
    with psycopg.connect(migrated_db_url, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_app_role_has_data_privileges_only(migrated_db_url, app_role):
    import psycopg

    name, pw, url = app_role
    report = roles.ensure_app_role(migrated_db_url, pw, role=name)
    assert report.tables > 20
    assert set(report.private) == {"vault_meta", "vault_item", "vault_blob", "vault_slot"}
    assert report.read_only == ["alembic_version"]
    assert report.definer == ["selfmcp_ensure_tool_call_partition"]
    again = roles.ensure_app_role(migrated_db_url, pw, role=name)  # safe to run again
    assert again.tables == report.tables

    assert roles.role_facts(url) == {"role": name, "superuser": False}
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("SELECT count(*) FROM tool_call")
        c.execute("SELECT count(*) FROM tool_call_default")
        c.execute("SELECT version_num FROM alembic_version")
        # the run-time DDL the app needs goes through the owner's function
        part = c.execute("SELECT selfmcp_ensure_tool_call_partition('2099-03-01')").fetchone()
        assert part[0] == "tool_call_y2099m03"
        for stmt in ("SELECT * FROM vault_meta", "SELECT * FROM vault_slot",
                     "UPDATE alembic_version SET version_num = version_num",
                     "CREATE TABLE app_made (id int)", "TRUNCATE tool_call_default",
                     "CREATE ROLE app_made_role", "CREATE SCHEMA app_made_schema",
                     "CREATE TEMP TABLE app_made_temp (id int)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(stmt)
        missing = [t for (t,) in c.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()").fetchall()
            if not t.startswith("vault_") and t not in ("alembic_version", part[0]) and not all(
                c.execute("SELECT has_table_privilege(format('%%I.%%I', current_schema(), "
                          "%s::text), %s)", (t, priv)).fetchone()[0]
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"))]
        assert missing == []  # a partition made later is reached through its parent


def test_owner_only_and_needs_password(migrated_db_url, app_role):
    name, pw, url = app_role
    with pytest.raises(roles.AppRoleError):
        roles.ensure_app_role(migrated_db_url, "", role=name)
    roles.ensure_app_role(migrated_db_url, pw, role=name)
    with pytest.raises(roles.AppRoleError):  # the app role cannot grant itself anything
        roles.ensure_app_role(url, pw, role=name)


def test_main_reads_the_password_from_the_environment_only(capsys):
    assert roles.main(["grant"], {}) == 2
    assert "SELFMCP_APP_DB_PASSWORD" in capsys.readouterr().err
    assert roles.main(["--password", "x"], {"SELFMCP_APP_DB_PASSWORD": "x"}) == 2


def test_vault_sequences_stay_closed_and_password_is_sent_hashed(migrated_db_url, app_role):
    """ADR 0068 #3: a vault table's own sequence is never granted, and the role's password
    reaches Postgres only as a SCRAM verifier."""
    import psycopg
    from psycopg import sql

    name, pw, url = app_role
    vault_t = sql.Identifier(f"vault_t_{secrets.token_hex(3)}")
    with psycopg.connect(migrated_db_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE TABLE {} (id int GENERATED ALWAYS AS IDENTITY)").format(
            vault_t))
        try:
            roles.ensure_app_role(migrated_db_url, pw, role=name)
            seq = admin.execute("SELECT pg_get_serial_sequence(%s, 'id')",
                                (vault_t.as_string(admin),)).fetchone()[0]
            assert seq
            assert not admin.execute("SELECT has_sequence_privilege(%s, %s, 'USAGE')",
                                     (name, seq)).fetchone()[0]
            stored = admin.execute("SELECT rolpassword FROM pg_authid WHERE rolname = %s",
                                   (name,)).fetchone()[0]
            assert stored.startswith("SCRAM-SHA-256$") and pw not in stored
        finally:
            admin.execute(sql.SQL("DROP TABLE {}").format(vault_t))
    assert roles.role_facts(url)["superuser"] is False  # the hashed password signs in


def test_no_temporary_objects_for_the_app_or_public(migrated_db_url, app_role):
    """ADR 0073 #4: TEMPORARY on the database is taken from PUBLIC and the app role."""
    import psycopg

    name, pw, url = app_role
    roles.ensure_app_role(migrated_db_url, pw, role=name)
    with psycopg.connect(migrated_db_url, autocommit=True) as admin:
        assert not admin.execute(
            "SELECT has_database_privilege(%s, current_database(), 'TEMPORARY')",
            (name,)).fetchone()[0]
        acl = admin.execute("SELECT coalesce(datacl::text, '') FROM pg_database WHERE "
                            "datname = current_database()").fetchone()[0]
        # PUBLIC's entry ("=...") holds no T (temporary) any more
        public = [e for e in acl.strip("{}").split(",") if e.startswith("=")]
        assert acl and all("T" not in e.split("/")[0] for e in public)
    with psycopg.connect(url, autocommit=True) as c, \
            pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("CREATE TEMPORARY TABLE app_made_temp (id int)")


def test_migrate_runs_on_a_newer_database_as_is(migrated_db_url, capsys, monkeypatch):
    """A rolled-back update leaves a revision this code does not know (expand-only): the
    old version's migrate one-shot must not fail on it (ADR 0081 #2)."""
    import psycopg

    from selfmcp_core.db import migrate
    from selfmcp_core.settings import Settings

    monkeypatch.setenv("SELFMCP_DATABASE_URL", migrated_db_url)  # roles.main reads it
    settings = Settings(database_url=migrated_db_url)  # type: ignore[arg-type]
    assert migrate.unknown_revision(settings) is None
    with psycopg.connect(migrated_db_url, autocommit=True) as c:
        (old,) = c.execute("SELECT version_num FROM alembic_version").fetchone()
        c.execute("UPDATE alembic_version SET version_num = '0999_from_a_newer_release'")
    pw, name = secrets.token_hex(16), f"t_app_{secrets.token_hex(4)}"
    try:
        assert migrate.unknown_revision(settings) == "0999_from_a_newer_release"
        code = roles.main(["migrate"], {"SELFMCP_APP_DB_PASSWORD": pw,
                                        "SELFMCP_APP_DB_ROLE": name})
        assert code == 0 and "newer than this version" in capsys.readouterr().out
    finally:
        with psycopg.connect(migrated_db_url, autocommit=True) as c:
            c.execute("UPDATE alembic_version SET version_num = %s", (old,))
            from psycopg import sql

            if c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
                c.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
                c.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
