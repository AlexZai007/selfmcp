"""vaultd's own database role: after ``provision`` the app's role cannot read or write the
vault tables, and the daemon's start-up report says who still can. Runs in a throwaway
schema with throwaway roles of the test database; everything it made is removed."""

import os
import secrets

import pytest

from selfmcp_vaultd import dbrole

pytestmark = [pytest.mark.m3, pytest.mark.vault]


def test_vault_tables_belong_to_vaultd_and_the_app_role_is_shut_out(migrated_db_url):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    tag = secrets.token_hex(4)
    schema, vault, app_role = f"vt_{tag}", f"vt_vault_{tag}", f"vt_app_{tag}"
    vault_pw, app_pw = secrets.token_urlsafe(12), secrets.token_urlsafe(12)
    ident = sql.Identifier

    def as_role(role: str, pw: str) -> str:
        return make_conninfo(migrated_db_url, user=role, password=pw,
                             options=f"-c search_path={schema}")

    admin = psycopg.connect(migrated_db_url, autocommit=True)
    try:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(ident(schema)))
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            ident(app_role), sql.Literal(app_pw)))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            ident(schema), ident(app_role)))
        for table in dbrole.TABLES:
            t = sql.SQL("{}.{}").format(ident(schema), ident(table))
            admin.execute(sql.SQL("CREATE TABLE {} (id int PRIMARY KEY)").format(t))
            admin.execute(sql.SQL("GRANT ALL ON {} TO {}").format(t, ident(app_role)))
        with psycopg.connect(as_role(app_role, app_pw), autocommit=True) as c:  # before
            c.execute("INSERT INTO vault_slot VALUES (1)")

        admin_scoped = make_conninfo(migrated_db_url, options=f"-c search_path={schema}")
        assert dbrole.provision(admin_scoped, vault, vault_pw) == [app_role]
        assert dbrole.provision(admin_scoped, vault, vault_pw) == []  # safe to run again

        with psycopg.connect(as_role(app_role, app_pw), autocommit=True) as c:
            for stmt in ("SELECT * FROM vault_slot", "INSERT INTO vault_slot VALUES (2)",
                         "UPDATE vault_item SET id = 1", "SELECT * FROM vault_meta"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(stmt)
        with psycopg.connect(as_role(vault, vault_pw), autocommit=True) as c:
            c.execute("INSERT INTO vault_slot VALUES (3)")
            assert c.execute("SELECT count(*) FROM vault_slot").fetchone()[0] == 2  # kept
        report = dbrole.access_report(as_role(vault, vault_pw))
        assert report["role"] == vault and app_role not in report["also_readable_by"]
        # a superuser is never shut out by grants, and the report says so
        me = admin.execute("SELECT current_user").fetchone()[0]
        assert me in report["also_readable_by"] and report["exclusive"] is False
        # ...unless it is the named database administrator (ADR 0070), listed apart
        named = dbrole.access_report(as_role(vault, vault_pw), admin_roles=(me,))
        assert named["exclusive"] is True and named["admin"] == [me]
        assert me not in named["also_readable_by"]
        # vaultd connected as that administrator itself (the overlay's fallback) is not
        # running on its own role: never exclusive (ADR 0068 #3)
        as_admin = dbrole.access_report(admin_scoped, admin_roles=(me,))
        assert as_admin["exclusive"] is False and as_admin["own_role"] is False
        # an app role that can still read the tables breaks exclusivity even then
        admin.execute(sql.SQL("GRANT SELECT ON {}.vault_meta TO {}").format(
            ident(schema), ident(app_role)))
        leaked = dbrole.access_report(as_role(vault, vault_pw), admin_roles=(me,))
        assert leaked["exclusive"] is False and leaked["also_readable_by"] == [app_role]
        assert app_role in dbrole.access_report(as_role(app_role, app_pw))["role"]
    finally:
        admin.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(ident(schema)))
        for role in (vault, app_role):
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                db = admin.execute("SELECT current_database()").fetchone()[0]
                admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(
                    ident(db), ident(role)))
                admin.execute(sql.SQL("DROP ROLE {}").format(ident(role)))
        admin.close()


def test_db_role_command_needs_both_urls():
    with pytest.raises(dbrole.DbRoleError):
        dbrole.main({"SELFMCP_VAULTD_DATABASE_URL": "postgresql://only-a-role@db/x"})
    with pytest.raises(dbrole.DbRoleError):
        dbrole.provision("postgresql://unused", "", os.urandom(4).hex())


def test_admin_roles_come_from_the_environment():
    from selfmcp_vaultd.settings import Settings

    env = {"SELFMCP_ENV": "test", "SELFMCP_VAULTD_DATABASE_URL": "postgresql://v@db/x",
           "SELFMCP_VAULTD_PEERS": "app=10001"}
    assert Settings.from_env(env).admin_roles == ()
    env["SELFMCP_VAULTD_ADMIN_ROLES"] = " selfmcp , ,other"
    assert Settings.from_env(env).admin_roles == ("selfmcp", "other")
