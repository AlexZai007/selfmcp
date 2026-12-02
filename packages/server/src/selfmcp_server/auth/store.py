"""Auth persistence: ``AuthStore`` protocol and the in-memory implementation.

``MemoryAuthStore`` backs unit tests and ``SELFMCP_USE_FAKES=1`` dev runs; the real one is
``store_sql.SqlAuthStore``. Both must behave the same (tests run against both).
Atomic operations (``consume_*``) contain no ``await`` in the memory version.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from selfmcp_server.auth.records import (
    BearerRow,
    ClientRec,
    CodeRec,
    ConnectionRec,
    OwnerRec,
    TokenRec,
)


class AuthStore(Protocol):
    async def get_owner(self) -> OwnerRec | None: ...
    async def create_owner(self, login: str, pw_hash: str, totp_enc: bytes | None) -> OwnerRec: ...
    async def claim_totp_step(self, owner_id: uuid.UUID, step: int) -> bool: ...  # atomic

    async def get_client(self, client_id: str) -> ClientRec | None: ...
    async def save_client(self, rec: ClientRec) -> ClientRec: ...  # upsert by client_id
    async def touch_client(self, rec_id: uuid.UUID, now: datetime) -> None: ...
    async def gc_clients(self, cutoff: datetime) -> int: ...  # unused DCR + CIMD rows

    async def create_connection(self, rec: ConnectionRec) -> None: ...
    async def get_connection(self, conn_id: uuid.UUID) -> ConnectionRec | None: ...
    async def list_connections(self) -> list[ConnectionRec]: ...
    async def revoke_connection(self, conn_id: uuid.UUID, now: datetime) -> bool: ...
    async def touch_connection(self, conn_id: uuid.UUID, now: datetime, ip: str | None) -> None: ...

    async def insert_token(self, rec: TokenRec) -> None: ...
    async def get_token(self, h: bytes) -> TokenRec | None: ...
    async def lookup_bearer(self, h: bytes) -> BearerRow | None: ...
    async def token_expiry(self, conn_id: uuid.UUID) -> datetime | None: ...
    async def consume_refresh(self, h: bytes, now: datetime) -> TokenRec | None: ...
    async def revoke_token(self, h: bytes, now: datetime) -> None: ...
    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int: ...

    async def insert_code(self, rec: CodeRec) -> None: ...
    async def consume_code(self, h: bytes, now: datetime) -> tuple[CodeRec | None, bool]: ...
    async def delete_expired_codes(self, now: datetime) -> int: ...

    async def log_event(self, kind: str, *, ok: bool, ip: str | None = None,
                        client_id: str | None = None, detail: str | None = None) -> None: ...


class MemoryAuthStore:
    def __init__(self) -> None:
        self.owners: list[OwnerRec] = []
        self.clients: dict[str, ClientRec] = {}
        self.connections: dict[uuid.UUID, ConnectionRec] = {}
        self.tokens: dict[bytes, TokenRec] = {}
        self.codes: dict[bytes, CodeRec] = {}
        self.events: list[dict[str, object]] = []
        self.totp_steps: dict[uuid.UUID, int] = {}

    async def get_owner(self) -> OwnerRec | None:
        return self.owners[0] if self.owners else None

    async def create_owner(self, login: str, pw_hash: str, totp_enc: bytes | None) -> OwnerRec:
        rec = OwnerRec(id=uuid.uuid4(), login=login, pw_hash=pw_hash, totp_secret_enc=totp_enc)
        self.owners.append(rec)
        return rec

    async def claim_totp_step(self, owner_id: uuid.UUID, step: int) -> bool:
        if step <= self.totp_steps.get(owner_id, -1):
            return False
        self.totp_steps[owner_id] = step
        return True

    async def get_client(self, client_id: str) -> ClientRec | None:
        rec = self.clients.get(client_id)
        return replace(rec) if rec else None

    async def save_client(self, rec: ClientRec) -> ClientRec:
        old = self.clients.get(rec.client_id)
        if old is not None:
            old.metadata, old.verified, old.kind = dict(rec.metadata), rec.verified, rec.kind
            return replace(old)
        self.clients[rec.client_id] = replace(rec)
        return replace(rec)

    async def touch_client(self, rec_id: uuid.UUID, now: datetime) -> None:
        for c in self.clients.values():
            if c.id == rec_id:
                c.last_used_at = now

    async def gc_clients(self, cutoff: datetime) -> int:
        used = {c.oauth_client_id for c in self.connections.values()}
        dead = [k for k, c in self.clients.items()
                if c.kind in ("dcr", "cimd") and c.last_used_at is None and c.created_at < cutoff
                and c.id not in used]
        dead_ids = {self.clients[k].id for k in dead}
        for k in dead:
            del self.clients[k]
        for h in [h for h, code in self.codes.items() if code.oauth_client_id in dead_ids]:
            del self.codes[h]
        return len(dead)

    async def create_connection(self, rec: ConnectionRec) -> None:
        self.connections[rec.id] = replace(rec)

    async def get_connection(self, conn_id: uuid.UUID) -> ConnectionRec | None:
        rec = self.connections.get(conn_id)
        return replace(rec) if rec else None

    async def list_connections(self) -> list[ConnectionRec]:
        return sorted((replace(c) for c in self.connections.values()),
                      key=lambda c: c.created_at)

    async def revoke_connection(self, conn_id: uuid.UUID, now: datetime) -> bool:
        conn = self.connections.get(conn_id)
        if conn is None:
            return False
        if conn.revoked_at is None:
            conn.revoked_at = now
        for t in self.tokens.values():
            if t.connection_id == conn_id and t.revoked_at is None:
                t.revoked_at = now
        return True

    async def touch_connection(self, conn_id: uuid.UUID, now: datetime, ip: str | None) -> None:
        conn = self.connections.get(conn_id)
        if conn is not None:
            conn.last_used_at = now
            conn.last_ip = ip or conn.last_ip

    async def insert_token(self, rec: TokenRec) -> None:
        if rec.hash in self.tokens:
            raise ValueError("duplicate token hash")
        self.tokens[rec.hash] = replace(rec)

    async def get_token(self, h: bytes) -> TokenRec | None:
        rec = self.tokens.get(h)
        return replace(rec) if rec else None

    async def lookup_bearer(self, h: bytes) -> BearerRow | None:
        tok = self.tokens.get(h)
        if tok is None:
            return None
        conn = self.connections[tok.connection_id]
        client_id = next((c.client_id for c in self.clients.values()
                          if c.id == conn.oauth_client_id), None)
        return BearerRow(token=replace(tok), connection=replace(conn), client_id=client_id)

    async def token_expiry(self, conn_id: uuid.UUID) -> datetime | None:
        exp = [t.expires_at for t in self.tokens.values()
               if t.connection_id == conn_id and t.revoked_at is None]
        return max(exp) if exp else None

    async def consume_refresh(self, h: bytes, now: datetime) -> TokenRec | None:
        tok = self.tokens.get(h)
        if tok is None or tok.kind != "refresh" or tok.used_at or tok.revoked_at:
            return None
        tok.used_at = now
        return replace(tok)

    async def revoke_token(self, h: bytes, now: datetime) -> None:
        tok = self.tokens.get(h)
        if tok is not None and tok.revoked_at is None:
            tok.revoked_at = now

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int:
        n = 0
        for t in self.tokens.values():
            if t.family_id == family_id and t.revoked_at is None:
                t.revoked_at = now
                n += 1
        return n

    async def insert_code(self, rec: CodeRec) -> None:
        self.codes[rec.code_hash] = replace(rec)

    async def consume_code(self, h: bytes, now: datetime) -> tuple[CodeRec | None, bool]:
        code = self.codes.get(h)
        if code is None:
            return None, False
        if code.used_at is not None:
            return replace(code), False
        code.used_at = now
        return replace(code), True

    async def delete_expired_codes(self, now: datetime) -> int:
        dead = [h for h, c in self.codes.items() if c.expires_at < now]
        for h in dead:
            del self.codes[h]
        return len(dead)

    async def log_event(self, kind: str, *, ok: bool, ip: str | None = None,
                        client_id: str | None = None, detail: str | None = None) -> None:
        self.events.append({"kind": kind, "ok": ok, "ip": ip, "client_id": client_id,
                            "detail": detail})
