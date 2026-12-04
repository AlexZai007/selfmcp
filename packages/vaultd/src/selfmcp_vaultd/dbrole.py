"""vaultd's own Postgres role (ARCH §6.4: vaultd is the only reader and writer of the
``vault_*`` tables). ``provision`` gives the tables to that role and takes every other
role's privileges on them away; ``access_report`` says who can still read them.

Defence in depth, not the boundary: what decides an authorization is sealed or inside item
ciphertext, so a writer of these tables can break the vault but not open it. A database
superuser is never locked out by grants, so this only holds when the app's database user is
not one. Nothing is dropped or deleted here.
"""

from __future__ import annotations

from typing import Any

TABLES = ("vault_meta", "vault_item", "vault_blob", "vault_slot")


class DbRoleError(Exception):
    pass


def _connect(conninfo: str, schema: str | None) -> Any:
    import psycopg
    from psycopg import sql

    conn = psycopg.connect(conninfo, autocommit=True, connect_timeout=5)
    if schema:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    return conn


def provision(admin_conninfo: str, role: str, password: str, *,
              schema: str | None = None) -> list[str]:
    """Create or update ``role``, make it the owner of the vault tables and revoke every
    other role's privileges on them. Run with a role that may do that (the database owner).
    Returns the roles that lost access. Safe to run again."""
    import psycopg
    from psycopg import sql

    if not role or not password:
        raise DbRoleError("role and password are required")
    who, revoked = sql.Identifier(role), []
    try:
        with _connect(admin_conninfo, schema) as conn:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s",
                                  (role,)).fetchone()
            verb = sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}" if exists
                           else "CREATE ROLE {} LOGIN PASSWORD {}")
            conn.execute(verb.format(who, sql.Literal(password)))
            ns = conn.execute("SELECT current_schema(), current_database()").fetchone()
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(ns[1]), who))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(ns[0]), who))
            for table in TABLES:
                t = sql.Identifier(table)
                conn.execute(sql.SQL("ALTER TABLE {} OWNER TO {}").format(t, who))
                conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(t))
                rows = conn.execute(
                    "SELECT DISTINCT grantee FROM information_schema.role_table_grants "
                    "WHERE table_schema = %s AND table_name = %s AND grantee NOT IN (%s, "
                    "'PUBLIC')", (ns[0], table, role)).fetchall()
                for (grantee,) in rows:
                    conn.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                        t, sql.Identifier(grantee)))
                    if grantee not in revoked:
                        revoked.append(grantee)
    except psycopg.Error as e:
        raise DbRoleError(f"database error: {type(e).__name__}") from e
    return revoked


def access_report(conninfo: str, *, schema: str | None = None,
                  admin_roles: tuple[str, ...] = ()) -> dict[str, Any]:
    """Who, besides the connected role, can read the vault tables. ``exclusive`` is what
    ARCH §6.4 asks for; the daemon logs this at start instead of assuming it.

    ``admin_roles`` names the database administrator the stack uses only to migrate and
    to hand out roles (ADR 0070: never the app's or the worker's connection). A superuser
    is never shut out by grants, so such a role is listed under ``admin`` and does not
    break ``exclusive``; any other role that can read the tables does. vaultd itself
    connected as such an administrator or as any superuser (the overlay's fallback before
    the installer's vault role step) is never ``exclusive`` either: that is not its own
    role (ADR 0068 #3)."""
    import psycopg

    try:
        with _connect(conninfo, schema) as conn:
            me, superuser = conn.execute(
                "SELECT rolname, rolsuper FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            ns = conn.execute("SELECT current_schema()").fetchone()[0]
            readers = conn.execute(
                "SELECT rolname FROM pg_roles WHERE rolcanlogin AND rolname <> current_user "
                "AND EXISTS (SELECT 1 FROM unnest(%s::text[]) t WHERE has_table_privilege("
                "rolname, quote_ident(%s) || '.' || quote_ident(t), 'SELECT')) "
                "ORDER BY rolname", (list(TABLES), ns)).fetchall()
    except psycopg.Error as e:
        raise DbRoleError(f"database error: {type(e).__name__}") from e
    admin = [r[0] for r in readers if r[0] in admin_roles]
    others = [r[0] for r in readers if r[0] not in admin_roles]
    shared = bool(superuser) or me in admin_roles
    return {"role": me, "exclusive": not others and not shared, "also_readable_by": others,
            "admin": admin, "own_role": not shared}


def main(env: dict[str, str]) -> int:
    """``selfmcp-vaultd db-role``: the role and password are those of
    ``SELFMCP_VAULTD_DATABASE_URL``; ``SELFMCP_VAULTD_ADMIN_DATABASE_URL`` does the work."""
    from urllib.parse import unquote, urlsplit

    target = urlsplit(env.get("SELFMCP_VAULTD_DATABASE_URL", ""))
    admin = env.get("SELFMCP_VAULTD_ADMIN_DATABASE_URL", "")
    if not (target.username and target.password and admin):
        raise DbRoleError("set SELFMCP_VAULTD_DATABASE_URL (role:password) and "
                          "SELFMCP_VAULTD_ADMIN_DATABASE_URL")
    schema = env.get("SELFMCP_VAULTD_SCHEMA") or None
    revoked = provision(admin, unquote(target.username), unquote(target.password),
                        schema=schema)
    print(f"vault tables now belong to {unquote(target.username)}; access revoked from: "
          f"{', '.join(revoked) or 'nobody'}")
    return 0
