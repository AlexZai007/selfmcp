"""The ``db`` section: rows of the ``export`` tables, dumped and loaded with ``COPY`` in
text format (ADR 0075 #2: the app image has no ``pg_dump``; text ``COPY`` loads into any
later schema of the same tables, because migrations are expand-only).

File ``db/data.dump``::

    b"SELFMCP-COPY/1\\n" | u32 index_len | index JSON | payload*

The index lists, per table in load order, its columns, row count and payload length.
Run as the database owner (like ``migrate``): the app role cannot read vaultd's tables.
"""

from __future__ import annotations

import json
import os
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import psycopg
from psycopg import sql

from selfmcp_core.contracts.bundle import (
    EXPORT_TABLES,
    NEVER_EXPORTED,
    SETTINGS_NOT_EXPORTED,
    BundleError,
    unclassified,
)

DUMP_MAGIC = b"SELFMCP-COPY/1\n"
MAX_INDEX = 1024 * 1024
# Rows that do not move even though their table does (ADR 0074 #5; ARCH §14.3).
ROW_FILTERS: dict[str, sql.Composable] = {
    "file": sql.SQL("saved"),  # only files the owner marked saved
    "settings": sql.SQL("NOT (key = ANY({}))").format(
        sql.Literal(sorted(SETTINGS_NOT_EXPORTED))),
}


class NotFresh(BundleError):
    """The target already holds an owner's data (import goes into a fresh install)."""


class NewerHead(BundleError):
    """The archive comes from a newer release than the target."""


@dataclass(frozen=True)
class TableDump:
    name: str
    columns: tuple[str, ...]
    rows: int
    size: int

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "columns": list(self.columns), "rows": self.rows,
                "size": self.size}


def public_tables(conn: psycopg.Connection[Any]) -> list[str]:
    rows = conn.execute(
        "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace "
        "AND c.relkind IN ('r', 'p') AND NOT c.relispartition ORDER BY 1").fetchall()
    return [r[0] for r in rows]


def current_head(conn: psycopg.Connection[Any]) -> str:
    row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    if row is None:
        raise BundleError("the database has no migration head")
    return str(row[0])


def copy_columns(conn: psycopg.Connection[Any], table: str) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = %s::regclass "
        "AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
        "ORDER BY a.attnum", (f'public."{table}"',)).fetchall()
    return tuple(r[0] for r in rows)


def load_order(conn: psycopg.Connection[Any], tables: Sequence[str]) -> list[str]:
    """Parents before children (foreign keys among ``tables``), else by name."""
    want = set(tables)
    edges: dict[str, set[str]] = {t: set() for t in tables}
    for child, parent in conn.execute(
            "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint "
            "WHERE contype = 'f'").fetchall():
        c, p = child.strip('"'), parent.strip('"')
        if c in want and p in want and c != p:
            edges[c].add(p)
    out: list[str] = []
    done: set[str] = set()
    while len(out) < len(want):
        ready = sorted(t for t in want - done if edges[t] <= done)
        if not ready:
            raise BundleError("foreign keys form a cycle among exported tables")
        out.extend(ready)
        done.update(ready)
    return out



def private_dir(path: Path) -> Path:
    """Make a staging folder only the owner can open (0700, whatever the umask); the
    folders below it keep the umask's mode (import moves some into the data folder),
    nobody else can reach them through this one."""
    path.mkdir(parents=True, exist_ok=False, mode=0o700)
    os.chmod(path, 0o700)
    return path


def open_private(path: Path) -> IO[bytes]:
    """Create a new staging file readable by the owner only (a umask can only narrow
    0600). ``O_EXCL``: an existing file, which would keep its old mode, is an error."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "wb")

def dump(conn: psycopg.Connection[Any], out: IO[bytes], staging: Path) -> list[TableDump]:
    """Write ``db/data.dump``. Refuses when a table has no policy (ADR 0074 #5)."""
    present = public_tables(conn)
    if missing := unclassified(present):
        raise BundleError("tables without an export policy: " + ", ".join(missing)
                          + " (update contracts.bundle.TABLE_POLICY)")
    tables = load_order(conn, [t for t in EXPORT_TABLES if t in present])
    index: list[TableDump] = []
    parts: list[Path] = []
    for i, t in enumerate(tables):
        assert t not in NEVER_EXPORTED
        cols = copy_columns(conn, t)
        q = sql.SQL("COPY (SELECT {} FROM {}{}) TO STDOUT").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in cols), sql.Identifier(t),
            sql.SQL(" WHERE ") + ROW_FILTERS[t] if t in ROW_FILTERS else sql.SQL(""))
        part = staging / f"{i:03d}.copy"
        rows = 0
        with open_private(part) as fh, conn.cursor().copy(q) as cp:
            for block in cp:
                b = bytes(block)
                rows += b.count(b"\n")
                fh.write(b)
        parts.append(part)
        index.append(TableDump(t, cols, rows, part.stat().st_size))
    raw = json.dumps({"tables": [d.to_json() for d in index]}, separators=(",", ":")).encode()
    out.write(DUMP_MAGIC + struct.pack(">I", len(raw)) + raw)
    for part in parts:
        with part.open("rb") as fh:
            while block := fh.read(1024 * 1024):
                out.write(block)
        part.unlink()
    return index


def read_index(src: IO[bytes]) -> list[TableDump]:
    head = src.read(len(DUMP_MAGIC) + 4)
    if head[:len(DUMP_MAGIC)] != DUMP_MAGIC:
        raise BundleError("db/data.dump is not a SelfMCP table dump")
    (n,) = struct.unpack(">I", head[len(DUMP_MAGIC):])
    if not 0 < n <= MAX_INDEX:
        raise BundleError("db/data.dump index too large")
    d = json.loads(src.read(n))
    out = []
    for t in d["tables"]:
        if t["name"] not in EXPORT_TABLES:
            raise BundleError(f"db/data.dump carries {str(t['name'])[:40]!r}, which never moves")
        out.append(TableDump(str(t["name"]), tuple(str(c) for c in t["columns"]),
                             int(t["rows"]), int(t["size"])))
    return out


def fresh_problems(conn: psycopg.Connection[Any]) -> list[str]:
    """What makes the target not fresh: an owner, a device, an initialised vault, any
    note-free data the owner made. Empty list = fresh."""
    probs = []
    checks = {
        "owner": "SELECT count(*) FROM owner",
        "device": "SELECT count(*) FROM device",
        "vault": "SELECT count(*) FROM vault_meta WHERE wrapped_vk IS NOT NULL",
        "vault_item": "SELECT count(*) FROM vault_item",
        "connector": "SELECT count(*) FROM connector",
        "outbox": "SELECT count(*) FROM outbox",
    }
    present = set(public_tables(conn))
    for name, q in checks.items():
        table = q.rsplit(" FROM ", 1)[1].split()[0]
        if table in present and (row := conn.execute(q).fetchone()) and row[0]:
            probs.append(name)
    return probs


def _referencing(conn: psycopg.Connection[Any], tables: set[str]) -> set[str]:
    """``tables`` plus every table whose foreign keys point into them (transitively)."""
    edges = [(c.strip('"'), p.strip('"')) for c, p in conn.execute(
        "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint "
        "WHERE contype = 'f'").fetchall()]
    out = set(tables)
    while True:
        more = {c for c, p in edges if p in out and c not in out}
        if not more:
            return out
        out |= more


def _bump_sequences(conn: psycopg.Connection[Any], table: str) -> None:
    for col, seq in conn.execute(
            "SELECT a.attname, pg_get_serial_sequence(%s, a.attname) FROM pg_attribute a "
            "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped",
            (f'public."{table}"', f'public."{table}"')).fetchall():
        if seq:
            conn.execute(sql.SQL(
                "SELECT setval({}, GREATEST((SELECT max({}) FROM {}), 1))").format(
                sql.Literal(seq), sql.Identifier(col), sql.Identifier(table)))


def check_compatible(conn: psycopg.Connection[Any], index: Sequence[TableDump]) -> set[str]:
    """Every archived table and column exists in the target. Run before the import
    touches any file (ADR 0080 #3); returns the target's tables."""
    present = set(public_tables(conn))
    for t in index:
        if t.name not in present:
            raise NewerHead(f"the target has no table {t.name!r}")
        target_cols = set(copy_columns(conn, t.name))
        if extra := [c for c in t.columns if c not in target_cols]:
            raise NewerHead(f"{t.name}: the target lacks column {extra[0]!r}")
    return present


def load(conn: psycopg.Connection[Any], src: IO[bytes], index: Sequence[TableDump],
         aside: Path) -> dict[str, int]:
    """Replace the content of every archived table, inside the caller's transaction.

    A fresh install already holds rows it made itself (built-in upstreams and catalog,
    vaultd's empty meta, defaults); ids differ between servers, so the archive's rows
    replace them. Nothing is lost: each replaced table's rows are first written to
    ``aside/<table>.copy`` (``COPY`` text with a header line of column names), the same
    "never delete, move aside" rule as the data dir."""
    present = check_compatible(conn, index)
    names = [t.name for t in index]
    clear = load_order(conn, sorted(_referencing(conn, set(names)) & present))
    aside.mkdir(parents=True, exist_ok=True)
    for name in reversed(clear):  # children first
        cols = copy_columns(conn, name)
        target = aside / f"{name}.copy"
        with target.open("wb") as fh:
            fh.write(("\t".join(cols) + "\n").encode())
            with conn.cursor().copy(sql.SQL("COPY (SELECT {} FROM {}) TO STDOUT").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    sql.Identifier(name))) as cp:
                for block in cp:
                    fh.write(bytes(block))
        conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(name)))
    counts: dict[str, int] = {}
    for t in index:  # already parents first (dump order)
        collist = sql.SQL(", ").join(sql.Identifier(c) for c in t.columns)
        left = t.size
        with conn.cursor().copy(sql.SQL("COPY {} ({}) FROM STDIN").format(
                sql.Identifier(t.name), collist)) as cp:
            while left > 0:
                block = src.read(min(left, 1024 * 1024))
                if not block:
                    raise BundleError("db/data.dump is cut off")
                cp.write(block)
                left -= len(block)
        row = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
            sql.Identifier(t.name))).fetchone()
        counts[t.name] = int(row[0]) if row else 0
        if counts[t.name] != t.rows:
            raise BundleError(f"{t.name}: {counts[t.name]} rows loaded, {t.rows} expected")
        _bump_sequences(conn, t.name)
    return counts
