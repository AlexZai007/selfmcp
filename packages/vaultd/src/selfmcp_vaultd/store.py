"""Storage of vaultd: ``vault_meta``, ``vault_item``, ``vault_blob``, ``vault_slot``
(migration 0005). vaultd is their only reader and writer (ADR 0040 #5).

``PgStore`` talks to Postgres with psycopg (no ORM); ``MemoryStore`` is the same interface
in dicts for unit tests. Everything secret that passes through here is ciphertext.
"""

from __future__ import annotations

import contextlib
import copy
import json
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

META_COLUMNS = ("kdf_params", "wrapped_vk", "wrapped_vk_recovery", "wrapped_sk", "passkey_pin",
                "totp_sealed", "relock_after_s", "max_unlock_s", "unlocked_at",
                "last_activity", "locked_reason", "reveal_open")


class StoreError(Exception):
    """The database is unreachable or answered with an error."""


@dataclass
class Meta:
    kdf_params: dict[str, Any] = field(default_factory=dict)
    wrapped_vk: bytes | None = None
    wrapped_vk_recovery: bytes | None = None
    wrapped_sk: bytes | None = None
    passkey_pin: bytes | None = None
    totp_sealed: bytes | None = None
    relock_after_s: int = 7 * 24 * 3600
    max_unlock_s: int = 30 * 24 * 3600
    unlocked_at: datetime | None = None
    last_activity: datetime | None = None
    locked_reason: str | None = None
    reveal_open: bool = True  # ADR 0096


@dataclass(frozen=True)
class ItemRow:
    id: str
    type: str
    cls: str
    title: str
    tags: tuple[str, ...]
    field_names: tuple[str, ...]
    bound_upstreams: tuple[str, ...]
    wrapped_key: bytes
    ciphertext: bytes
    version: int
    origin: str
    core_created: bool
    created_at: datetime
    updated_at: datetime
    trashed_at: datetime | None = None


@dataclass(frozen=True)
class SlotRow:
    upstream_id: str
    slot: str
    direction: str  # input | output
    item_id: str | None = None
    field: str | None = None


@dataclass(frozen=True)
class ChunkRow:
    blob_id: str
    seq: int
    item_id: str
    ciphertext: bytes
    size: int
    last: bool


class Store(Protocol):
    def load_meta(self) -> Meta | None: ...
    def save_meta(self, meta: Meta) -> None: ...
    def insert_item(self, row: ItemRow) -> None: ...
    def get_item(self, item_id: str) -> ItemRow | None: ...
    def update_item(self, row: ItemRow, expect_version: int) -> bool: ...
    def list_items(self) -> list[ItemRow]: ...
    def put_chunk(self, row: ChunkRow) -> None: ...
    def get_chunk(self, blob_id: str, seq: int) -> ChunkRow | None: ...
    def blob_ids(self) -> dict[str, list[str]]: ...
    def drop_blob(self, blob_id: str) -> None: ...
    def slots(self, upstream_id: str) -> list[SlotRow]: ...
    def slots_of_item(self, item_id: str) -> list[SlotRow]: ...
    def put_slot(self, row: SlotRow) -> None: ...
    def delete_slot(self, upstream_id: str, slot: str) -> None: ...
    def ping(self) -> bool: ...
    def close(self) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self.meta: Meta | None = None
        self.items: dict[str, ItemRow] = {}
        self.chunks: dict[tuple[str, int], ChunkRow] = {}
        self.slot_rows: dict[tuple[str, str], SlotRow] = {}
        self.available = True

    def _check(self) -> None:
        if not self.available:
            raise StoreError("store unavailable")

    def load_meta(self) -> Meta | None:
        self._check()
        return copy.deepcopy(self.meta)

    def save_meta(self, meta: Meta) -> None:
        self._check()
        self.meta = copy.deepcopy(meta)

    def insert_item(self, row: ItemRow) -> None:
        self._check()
        self.items[row.id] = row

    def get_item(self, item_id: str) -> ItemRow | None:
        self._check()
        return self.items.get(item_id)

    def update_item(self, row: ItemRow, expect_version: int) -> bool:
        self._check()
        old = self.items.get(row.id)
        if old is None or old.version != expect_version:
            return False
        self.items[row.id] = row
        return True

    def list_items(self) -> list[ItemRow]:
        self._check()
        return list(self.items.values())

    def put_chunk(self, row: ChunkRow) -> None:
        self._check()
        self.chunks[(row.blob_id, row.seq)] = row

    def get_chunk(self, blob_id: str, seq: int) -> ChunkRow | None:
        self._check()
        return self.chunks.get((blob_id, seq))

    def blob_ids(self) -> dict[str, list[str]]:
        self._check()
        out: dict[str, list[str]] = {}
        for c in self.chunks.values():
            if c.last:
                out.setdefault(c.item_id, []).append(c.blob_id)
        return out

    def drop_blob(self, blob_id: str) -> None:
        self._check()
        for k in [k for k in self.chunks if k[0] == blob_id]:
            del self.chunks[k]

    def slots(self, upstream_id: str) -> list[SlotRow]:
        self._check()
        return [s for (u, _), s in self.slot_rows.items() if u == upstream_id]

    def slots_of_item(self, item_id: str) -> list[SlotRow]:
        self._check()
        return [s for s in self.slot_rows.values() if s.item_id == item_id]

    def put_slot(self, row: SlotRow) -> None:
        self._check()
        self.slot_rows[(row.upstream_id, row.slot)] = row

    def delete_slot(self, upstream_id: str, slot: str) -> None:
        self._check()
        self.slot_rows.pop((upstream_id, slot), None)

    def ping(self) -> bool:
        return self.available

    def close(self) -> None:
        return None


_ITEM_COLS = ("id, type, class, title, tags, field_names, bound_upstreams, wrapped_key, "
              "ciphertext, version, origin, core_created, created_at, updated_at, trashed_at")


def _item(r: Sequence[Any]) -> ItemRow:
    return ItemRow(r[0], r[1], r[2], r[3], tuple(r[4]), tuple(r[5]), tuple(r[6]), bytes(r[7]),
                   bytes(r[8]), r[9], r[10], r[11], r[12], r[13], r[14])


class PgStore:
    """One autocommit psycopg connection, reopened on failure. ``schema`` lets tests keep
    their rows apart in a shared database; production uses the default search path."""

    def __init__(self, conninfo: str, *, schema: str | None = None,
                 connect_timeout: int = 5) -> None:
        self._conninfo, self._schema, self._timeout = conninfo, schema, connect_timeout
        self._conn: Any = None
        self._lock = threading.RLock()

    def _connection(self) -> Any:
        import psycopg

        if self._conn is None or self._conn.closed:
            conn = psycopg.connect(self._conninfo, autocommit=True,
                                   connect_timeout=self._timeout)
            if self._schema:
                from psycopg import sql

                conn.execute(sql.SQL("SET search_path TO {}").format(
                    sql.Identifier(self._schema)))
            self._conn = conn
        return self._conn

    def _run(self, query: str, params: Sequence[Any] = (), *, fetch: bool = False) -> Any:
        import psycopg

        with self._lock:
            for attempt in (0, 1):
                try:
                    cur = self._connection().execute(query, params)
                    return cur.fetchall() if fetch else cur.rowcount
                except psycopg.OperationalError as e:
                    self.close()
                    if attempt:
                        raise StoreError("database unavailable") from e
                except psycopg.Error as e:
                    raise StoreError(f"database error: {type(e).__name__}") from e
        raise StoreError("database unavailable")  # pragma: no cover

    def load_meta(self) -> Meta | None:
        rows = self._run(f"SELECT {', '.join(META_COLUMNS)} FROM vault_meta WHERE id = 1",  # noqa: S608
                         fetch=True)
        if not rows:
            return None
        r = rows[0]
        blob = [None if v is None else bytes(v) for v in r[1:6]]
        return Meta(dict(r[0] or {}), blob[0], blob[1], blob[2], blob[3], blob[4],
                    r[6], r[7], r[8], r[9], r[10], bool(r[11]) if r[11] is not None else True)

    def save_meta(self, meta: Meta) -> None:
        cols = ", ".join(META_COLUMNS)
        sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in META_COLUMNS)
        marks = ", ".join(["%s"] * len(META_COLUMNS))
        self._run(
            f"INSERT INTO vault_meta (id, {cols}, updated_at) VALUES (1, {marks}, now()) "  # noqa: S608
            f"ON CONFLICT (id) DO UPDATE SET {sets}, updated_at = now()",
            (json.dumps(meta.kdf_params), meta.wrapped_vk, meta.wrapped_vk_recovery,
             meta.wrapped_sk, meta.passkey_pin, meta.totp_sealed, meta.relock_after_s,
             meta.max_unlock_s, meta.unlocked_at, meta.last_activity, meta.locked_reason,
             meta.reveal_open))

    def insert_item(self, row: ItemRow) -> None:
        self._run(
            f"INSERT INTO vault_item ({_ITEM_COLS}) VALUES "  # noqa: S608
            "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (row.id, row.type, row.cls, row.title, list(row.tags), list(row.field_names),
             list(row.bound_upstreams), row.wrapped_key, row.ciphertext, row.version,
             row.origin, row.core_created, row.created_at, row.updated_at, row.trashed_at))

    def get_item(self, item_id: str) -> ItemRow | None:
        rows = self._run(f"SELECT {_ITEM_COLS} FROM vault_item WHERE id = %s",  # noqa: S608
                         (item_id,), fetch=True)
        return _item(rows[0]) if rows else None

    def update_item(self, row: ItemRow, expect_version: int) -> bool:
        n = self._run(
            "UPDATE vault_item SET type=%s, class=%s, title=%s, tags=%s, field_names=%s, "
            "bound_upstreams=%s, wrapped_key=%s, ciphertext=%s, version=%s, origin=%s, "
            "core_created=%s, updated_at=%s, trashed_at=%s WHERE id=%s AND version=%s",
            (row.type, row.cls, row.title, list(row.tags), list(row.field_names),
             list(row.bound_upstreams), row.wrapped_key, row.ciphertext, row.version,
             row.origin, row.core_created, row.updated_at, row.trashed_at, row.id,
             expect_version))
        return bool(n == 1)

    def list_items(self) -> list[ItemRow]:
        return [_item(r) for r in self._run(
            f"SELECT {_ITEM_COLS} FROM vault_item ORDER BY created_at, id", fetch=True)]  # noqa: S608

    def put_chunk(self, row: ChunkRow) -> None:
        self._run("INSERT INTO vault_blob (id, seq, item_id, ciphertext, size, last) "
                  "VALUES (%s,%s,%s,%s,%s,%s)",
                  (row.blob_id, row.seq, row.item_id, row.ciphertext, row.size, row.last))

    def get_chunk(self, blob_id: str, seq: int) -> ChunkRow | None:
        rows = self._run("SELECT id, seq, item_id, ciphertext, size, last FROM vault_blob "
                         "WHERE id = %s AND seq = %s", (blob_id, seq), fetch=True)
        if not rows:
            return None
        r = rows[0]
        return ChunkRow(r[0], r[1], r[2], bytes(r[3]), r[4], r[5])

    def blob_ids(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for item_id, blob_id in self._run(
                "SELECT item_id, id FROM vault_blob WHERE last ORDER BY created_at, id",
                fetch=True):
            out.setdefault(item_id, []).append(blob_id)
        return out

    def drop_blob(self, blob_id: str) -> None:
        # Only ever an upload that never finished: nothing the owner stored is deleted.
        self._run("DELETE FROM vault_blob WHERE id = %s AND NOT EXISTS "
                  "(SELECT 1 FROM vault_blob b WHERE b.id = %s AND b.last)", (blob_id, blob_id))

    def slots(self, upstream_id: str) -> list[SlotRow]:
        return [SlotRow(*r) for r in self._run(
            "SELECT upstream_id, slot, direction, item_id, field FROM vault_slot "
            "WHERE upstream_id = %s ORDER BY slot", (upstream_id,), fetch=True)]

    def slots_of_item(self, item_id: str) -> list[SlotRow]:
        return [SlotRow(*r) for r in self._run(
            "SELECT upstream_id, slot, direction, item_id, field FROM vault_slot "
            "WHERE item_id = %s", (item_id,), fetch=True)]

    def put_slot(self, row: SlotRow) -> None:
        self._run(
            "INSERT INTO vault_slot (upstream_id, slot, direction, item_id, field) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (upstream_id, slot) DO UPDATE SET "
            "direction = EXCLUDED.direction, item_id = EXCLUDED.item_id, "
            "field = EXCLUDED.field, updated_at = now()",
            (row.upstream_id, row.slot, row.direction, row.item_id, row.field))

    def delete_slot(self, upstream_id: str, slot: str) -> None:
        self._run("DELETE FROM vault_slot WHERE upstream_id = %s AND slot = %s",
                  (upstream_id, slot))

    def ping(self) -> bool:
        try:
            self._run("SELECT 1", fetch=True)
            return True
        except StoreError:
            return False

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None


__all__ = ["ChunkRow", "ItemRow", "MemoryStore", "Meta", "PgStore", "SlotRow", "Store",
           "StoreError", "replace"]
