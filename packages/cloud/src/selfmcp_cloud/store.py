"""The control plane's own state: invites, tenants, sign-ups, the console owner, sessions,
provisioning events and an audit trail. One SQLite file; nothing of a tenant's data.

Secrets are stored as hashes only (invite codes, sessions, the console setup token). The
tester's one-time owner-setup token is kept until the tester finished the setup or it
expired (two hours), so a reload of the sign-up page shows the same link.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS invite (
  id INTEGER PRIMARY KEY, code_hash TEXT UNIQUE NOT NULL, hint TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', max_uses INTEGER NOT NULL DEFAULT 1,
  uses INTEGER NOT NULL DEFAULT 0, expires_at REAL, revoked INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tenant (
  name TEXT PRIMARY KEY, status TEXT NOT NULL, project TEXT NOT NULL, dir TEXT NOT NULL,
  port INTEGER NOT NULL UNIQUE, primary_host TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]',
  limits TEXT NOT NULL DEFAULT '{}', adopted INTEGER NOT NULL DEFAULT 0,
  invite_id INTEGER, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  last_error TEXT NOT NULL DEFAULT '', version TEXT NOT NULL DEFAULT '',
  trash TEXT NOT NULL DEFAULT '', setup_done INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS signup (
  id_hash TEXT PRIMARY KEY, invite_id INTEGER NOT NULL, tenant TEXT,
  created_at REAL NOT NULL, setup_token TEXT NOT NULL DEFAULT '',
  setup_token_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, ts REAL NOT NULL, step TEXT NOT NULL,
  state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS admin (
  id INTEGER PRIMARY KEY CHECK (id = 1), password_hash TEXT NOT NULL,
  totp_secret TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS admin_setup (
  id INTEGER PRIMARY KEY CHECK (id = 1), token_hash TEXT NOT NULL, expires_at REAL NOT NULL,
  password_hash TEXT NOT NULL DEFAULT '', totp_secret TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS session (
  id_hash TEXT PRIMARY KEY, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  csrf TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

LIVE = ("provisioning", "ready", "failed", "suspended", "updating")


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class Tenant:
    name: str
    status: str
    project: str
    dir: str
    port: int
    primary_host: str
    aliases: list[str] = field(default_factory=list)
    limits: dict[str, Any] = field(default_factory=dict)
    adopted: bool = False
    invite_id: int | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    last_error: str = ""
    version: str = ""
    trash: str = ""
    setup_done: bool = False

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Tenant:
        return cls(name=r["name"], status=r["status"], project=r["project"], dir=r["dir"],
                   port=r["port"], primary_host=r["primary_host"],
                   aliases=json.loads(r["aliases"]), limits=json.loads(r["limits"]),
                   adopted=bool(r["adopted"]), invite_id=r["invite_id"],
                   created_at=r["created_at"], updated_at=r["updated_at"],
                   last_error=r["last_error"], version=r["version"], trash=r["trash"],
                   setup_done=bool(r["setup_done"]))

    @property
    def url(self) -> str:
        return f"https://{self.primary_host}"


@dataclass
class Invite:
    id: int
    hint: str
    note: str
    max_uses: int
    uses: int
    expires_at: float | None
    revoked: bool
    created_at: float

    def usable(self, now: float) -> bool:
        return (not self.revoked and self.uses < self.max_uses
                and (self.expires_at is None or self.expires_at > now))


class Store:
    def __init__(self, path: str | Path, clock: Any = time.time) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.clock = clock

    def _x(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.db.execute(sql, args)

    # ------------------------------------------------------------------ invites
    def create_invite(self, *, note: str = "", max_uses: int = 1,
                      ttl_days: float | None = 14) -> tuple[Invite, str]:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
        raw = "".join(secrets.choice(alphabet) for _ in range(12))
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        now = self.clock()
        exp = now + ttl_days * 86400 if ttl_days else None
        cur = self._x("INSERT INTO invite (code_hash, hint, note, max_uses, expires_at, "
                      "created_at) VALUES (?,?,?,?,?,?)",
                      (sha(normalize_code(code)), code[-4:], note[:120], max(1, max_uses),
                       exp, now))
        inv = self.invite(int(cur.lastrowid or 0))
        assert inv is not None
        return inv, code

    def invite(self, invite_id: int) -> Invite | None:
        r = self._x("SELECT * FROM invite WHERE id=?", (invite_id,)).fetchone()
        return _invite(r) if r else None

    def invite_by_code(self, code: str) -> Invite | None:
        r = self._x("SELECT * FROM invite WHERE code_hash=?",
                    (sha(normalize_code(code)),)).fetchone()
        return _invite(r) if r else None

    def invites(self) -> list[Invite]:
        return [_invite(r) for r in self._x("SELECT * FROM invite ORDER BY id DESC")]

    def revoke_invite(self, invite_id: int) -> None:
        self._x("UPDATE invite SET revoked=1 WHERE id=?", (invite_id,))

    def use_invite(self, invite_id: int) -> bool:
        """Atomically count one use; False when it is used up, expired or revoked."""
        now = self.clock()
        cur = self._x("UPDATE invite SET uses = uses + 1 WHERE id=? AND revoked=0 AND "
                      "uses < max_uses AND (expires_at IS NULL OR expires_at > ?)",
                      (invite_id, now))
        return cur.rowcount == 1

    def unuse_invite(self, invite_id: int) -> None:
        self._x("UPDATE invite SET uses = max(uses - 1, 0) WHERE id=?", (invite_id,))

    # ------------------------------------------------------------------ tenants
    def add_tenant(self, t: Tenant) -> None:
        now = self.clock()
        self._x("INSERT INTO tenant (name, status, project, dir, port, primary_host, aliases, "
                "limits, adopted, invite_id, created_at, updated_at, version, setup_done) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.name, t.status, t.project, t.dir, t.port, t.primary_host,
                 json.dumps(t.aliases), json.dumps(t.limits), int(t.adopted), t.invite_id,
                 t.created_at or now, now, t.version, int(t.setup_done)))

    def tenant(self, name: str) -> Tenant | None:
        r = self._x("SELECT * FROM tenant WHERE name=?", (name,)).fetchone()
        return Tenant.from_row(r) if r else None

    def tenants(self, *, live_only: bool = False) -> list[Tenant]:
        rows = self._x("SELECT * FROM tenant ORDER BY created_at").fetchall()
        out = [Tenant.from_row(r) for r in rows]
        return [t for t in out if t.status in LIVE] if live_only else out

    def update_tenant(self, name: str, **fields: Any) -> None:
        if not fields:
            return
        cols, vals = [], []
        for k, v in fields.items():
            if k not in ("status", "aliases", "limits", "last_error", "version", "trash",
                         "setup_done", "primary_host", "port", "dir", "project"):
                raise ValueError(f"unknown tenant field {k}")
            cols.append(f"{k}=?")
            vals.append(json.dumps(v) if k in ("aliases", "limits") else
                        int(v) if isinstance(v, bool) else v)
        vals += [self.clock(), name]
        self._x(f"UPDATE tenant SET {', '.join(cols)}, updated_at=? WHERE name=?",  # noqa: S608
                tuple(vals))

    def rename_away(self, name: str, new_name: str) -> None:
        """A trashed tenant gives its name and port back: the row stays under ``new_name``
        (with a negative placeholder port) for the console's trash list."""
        low = self._x("SELECT min(port) FROM tenant").fetchone()[0] or 0
        self._x("UPDATE tenant SET name=?, port=? WHERE name=?",
                (new_name, min(low, 0) - 1, name))

    def taken_names(self) -> set[str]:
        return {r[0] for r in self._x("SELECT name FROM tenant WHERE status != 'purged'")}

    def free_port(self, first: int) -> int:
        used = {r[0] for r in self._x("SELECT port FROM tenant")}
        p = first
        while p in used:
            p += 1
        return p

    # ------------------------------------------------------------------ sign-ups
    def new_signup(self, invite_id: int) -> str:
        sid = secrets.token_urlsafe(24)
        self._x("INSERT INTO signup (id_hash, invite_id, created_at) VALUES (?,?,?)",
                (sha(sid), invite_id, self.clock()))
        return sid

    def signup(self, sid: str) -> sqlite3.Row | None:
        if not sid:
            return None
        row: sqlite3.Row | None = self._x("SELECT * FROM signup WHERE id_hash=?",
                                          (sha(sid),)).fetchone()
        return row

    def signup_set(self, sid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE signup SET {cols} WHERE id_hash=?",  # noqa: S608
                (*fields.values(), sha(sid)))

    # ------------------------------------------------------------------ events
    def event(self, tenant: str, step: str, state: str, message: str = "") -> None:
        self._x("INSERT INTO event (tenant, ts, step, state, message) VALUES (?,?,?,?,?)",
                (tenant, self.clock(), step, state, message[:500]))

    def events(self, tenant: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._x("SELECT * FROM event WHERE tenant=? ORDER BY id DESC LIMIT ?",
                       (tenant, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------ audit / kv
    def audit(self, actor: str, action: str, detail: str = "") -> None:
        self._x("INSERT INTO audit (ts, actor, action, detail) VALUES (?,?,?,?)",
                (self.clock(), actor, action, detail[:500]))

    def audits(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self._x("SELECT * FROM audit ORDER BY id DESC LIMIT ?",
                                         (limit,))]

    def get(self, k: str, default: str = "") -> str:
        r = self._x("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return str(r[0]) if r else default

    def put(self, k: str, v: str) -> None:
        self._x("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (k, v))


def normalize_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def _invite(r: sqlite3.Row) -> Invite:
    return Invite(id=r["id"], hint=r["hint"], note=r["note"], max_uses=r["max_uses"],
                  uses=r["uses"], expires_at=r["expires_at"], revoked=bool(r["revoked"]),
                  created_at=r["created_at"])
