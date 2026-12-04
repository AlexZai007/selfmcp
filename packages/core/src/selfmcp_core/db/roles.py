"""The app's own Postgres role (ADR 0070): app and worker connect as a role that is not a
superuser and holds only data privileges; migrations run as the database owner.

``ensure_app_role`` (run by the owner after every migration, ``python -m
selfmcp_core.db.roles migrate``) creates or updates the role and grants it SELECT, INSERT,
UPDATE, DELETE on every table of the schema except vaultd's ``vault_*`` tables (ARCH §6.4:
vaultd is their only reader) and read-only on ``alembic_version``. It never grants CREATE,
TRUNCATE, REFERENCES or TRIGGER, and it re-runs cleanly: a new migration's tables get their
grants on the next start. TEMPORARY on the database is revoked from PUBLIC and from the
role. Nothing is dropped or deleted here.

The one schema change the app makes at run time, a monthly ``tool_call`` partition
(``selfmcp_ensure_tool_call_partition``), runs with the owner's rights: the function is set
``SECURITY DEFINER`` with a fixed ``search_path`` (``pg_temp`` last), so the app role needs
no CREATE privilege anywhere.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any

APP_ROLE = "selfmcp_app"
# Tables the app never gets: vaultd's (ARCH §6.4, ADR 0049, 0064). A prefix, so a later
# vault table is excluded without a code change here.
PRIVATE_PREFIXES = ("vault_",)
READ_ONLY_TABLES = ("alembic_version",)
# Functions the app calls that need the owner's rights (DDL), by signature.
DEFINER_FUNCTIONS = ("selfmcp_ensure_tool_call_partition(date)",)
DATA_PRIVILEGES = "SELECT, INSERT, UPDATE, DELETE"
EXTRA_PRIVILEGES = "TRUNCATE, REFERENCES, TRIGGER"
ROLE_ATTRS = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT"


class AppRoleError(Exception):
    pass


@dataclass
class AppRoleReport:
    role: str
    tables: int = 0
    read_only: list[str] = field(default_factory=list)
    private: list[str] = field(default_factory=list)
    definer: list[str] = field(default_factory=list)

    def line(self) -> str:
        return (f"app role {self.role}: data access to {self.tables} tables; read-only "
                f"{', '.join(self.read_only) or 'none'}; no access to "
                f"{', '.join(self.private) or 'none'}")


def is_private(table: str) -> bool:
    return table.startswith(PRIVATE_PREFIXES)


def _connect(conninfo: str, schema: str | None) -> Any:
    import psycopg
    from psycopg import sql

    conn = psycopg.connect(conninfo, autocommit=True, connect_timeout=10)
    if schema:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    return conn


def ensure_app_role(owner_conninfo: str, password: str, *, role: str = APP_ROLE,
                    schema: str | None = None) -> AppRoleReport:
    """Create or update ``role`` with ``password`` and set its grants. Run as the owner of
    the schema's tables (the role that ran the migrations)."""
    import psycopg
    from psycopg import sql

    if not role or not password:
        raise AppRoleError("role and password are required")
    who, report = sql.Identifier(role), AppRoleReport(role=role)
    try:
        with _connect(owner_conninfo, schema) as conn:
            me = conn.execute("SELECT current_user").fetchone()[0]
            if me == role:
                raise AppRoleError("run this as the database owner, not as the app role")
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s",
                                  (role,)).fetchone()
            verb = "ALTER ROLE {} " if exists else "CREATE ROLE {} "
            # The SCRAM verifier, never the password itself: a logged statement (``ddl``
            # logging, a failed statement) then holds nothing that signs in (ADR 0068 #3).
            verifier = conn.pgconn.encrypt_password(password.encode(), role.encode(),
                                                    b"scram-sha-256").decode()
            conn.execute(sql.SQL(verb + ROLE_ATTRS + " PASSWORD {}").format(
                who, sql.Literal(verifier)))
            ns, db = conn.execute("SELECT current_schema(), current_database()").fetchone()
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db), who))
            # No temporary objects: a temp table or function in ``pg_temp`` is a place to
            # shadow names for a SECURITY DEFINER caller and to stage data unseen. PUBLIC
            # holds TEMPORARY by default, so it is taken from PUBLIC and from the role
            # (ADR 0073 #4). The app never creates temporary objects.
            conn.execute(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(db)))
            conn.execute(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM {}").format(
                sql.Identifier(db), who))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(ns), who))
            conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                sql.Identifier(ns), who))
            rows = conn.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                "c.relnamespace WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm') "
                "ORDER BY c.relname", (ns,)).fetchall()
            # Grant first, then take away what is not needed: the stack may be running
            # while this re-runs, and the app must never lose a privilege it uses.
            for (table,) in rows:
                t = sql.Identifier(table)
                if is_private(table):
                    conn.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(t, who))
                    report.private.append(table)
                    continue
                if table in READ_ONLY_TABLES:
                    conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(t, who))
                    conn.execute(sql.SQL("REVOKE INSERT, UPDATE, DELETE, " + EXTRA_PRIVILEGES
                                         + " ON {} FROM {}").format(t, who))
                    report.read_only.append(table)
                    continue
                conn.execute(sql.SQL("GRANT " + DATA_PRIVILEGES + " ON {} TO {}").format(
                    t, who))
                conn.execute(sql.SQL("REVOKE " + EXTRA_PRIVILEGES + " ON {} FROM {}").format(
                    t, who))
                report.tables += 1
            # Sequences one by one, never a vault table's (by name or by the table that
            # owns it), so a later identity column on a vault table stays vaultd's.
            seqs = conn.execute(
                "SELECT s.relname, (SELECT t.relname FROM pg_depend d JOIN pg_class t ON "
                "t.oid = d.refobjid WHERE d.classid = 'pg_class'::regclass AND d.objid = "
                "s.oid AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i') "
                "LIMIT 1) FROM pg_class s JOIN pg_namespace n ON n.oid = s.relnamespace "
                "WHERE n.nspname = %s AND s.relkind = 'S' ORDER BY s.relname", (ns,)).fetchall()
            for seq, owner_table in seqs:
                q = sql.Identifier(seq)
                if is_private(seq) or (owner_table and is_private(owner_table)):
                    conn.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(q, who))
                    continue
                conn.execute(sql.SQL("GRANT USAGE, SELECT, UPDATE ON SEQUENCE {} TO {}"
                                     ).format(q, who))
            for sig in DEFINER_FUNCTIONS:
                if conn.execute("SELECT to_regprocedure(%s)", (f"{ns}.{sig}",)).fetchone()[0]:
                    fn = sql.SQL("{}.").format(sql.Identifier(ns)) + sql.SQL(sig)
                    conn.execute(sql.SQL("ALTER FUNCTION {} SECURITY DEFINER SET search_path "
                                         "= {}, pg_temp").format(fn, sql.Identifier(ns)))
                    report.definer.append(sig.split("(", 1)[0])
    except psycopg.Error as e:
        raise AppRoleError(f"database error: {type(e).__name__}") from e
    return report


def role_facts(conninfo: str) -> dict[str, Any]:
    """Who this connection is and whether it is a superuser (for checks and tests)."""
    import psycopg

    try:
        with _connect(conninfo, None) as conn:
            name, superuser = conn.execute(
                "SELECT rolname, rolsuper FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
    except psycopg.Error as e:
        raise AppRoleError(f"database error: {type(e).__name__}") from e
    return {"role": name, "superuser": bool(superuser)}


def main(argv: list[str], env: dict[str, str]) -> int:
    """``python -m selfmcp_core.db.roles migrate|grant``.

    ``migrate``: Alembic upgrade to head (skipped when the database is at a newer
    revision than this code knows: a rolled-back update), then the grants. ``grant``:
    only the grants.
    The owner's URL is ``SELFMCP_DATABASE_URL``; the app role's password is
    ``SELFMCP_APP_DB_PASSWORD`` (environment only, never an argument)."""
    if len(argv) != 1 or argv[0] not in ("migrate", "grant"):
        print("usage: python -m selfmcp_core.db.roles migrate|grant", file=sys.stderr)
        return 2
    password = env.get("SELFMCP_APP_DB_PASSWORD", "")
    if not password:
        print("error: set SELFMCP_APP_DB_PASSWORD", file=sys.stderr)
        return 2
    from selfmcp_core.settings import Settings

    settings = Settings()
    if argv[0] == "migrate":
        from selfmcp_core.db import migrate

        newer = migrate.unknown_revision(settings)
        if newer is not None:
            # a rolled-back update left a newer (expand-only) schema: run on it as is
            print(f"database is at {newer}, newer than this version: left as is")
        else:
            migrate.upgrade(settings)
            print("database at head")
    try:
        report = ensure_app_role(settings.libpq_conninfo(), password,
                                 role=env.get("SELFMCP_APP_DB_ROLE") or APP_ROLE)
    except AppRoleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(report.line())
    return 0


if __name__ == "__main__":  # pragma: no cover - container entry
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
