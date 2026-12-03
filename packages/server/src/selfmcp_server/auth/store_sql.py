"""Postgres implementation of ``AuthStore`` over the WS0 models (ARCH §16)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import and_, delete, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.db.models.auth import (
    AuthCode,
    AuthEvent,
    ClientConnection,
    OAuthClient,
    Owner,
    Token,
)
from selfmcp_core.scrub import scrub
from selfmcp_server.auth.records import (
    BearerRow,
    ClientRec,
    CodeRec,
    ConnectionRec,
    OwnerRec,
    TokenRec,
)

SessionSource = Callable[[], async_sessionmaker[AsyncSession]]


def _owner(o: Owner) -> OwnerRec:
    return OwnerRec(id=o.id, login=o.login, pw_hash=o.pw_hash, totp_secret_enc=o.totp_secret_enc)


def _client(c: OAuthClient) -> ClientRec:
    return ClientRec(id=c.id, client_id=c.client_id, kind=c.kind, metadata=dict(c.metadata_json),
                     verified=c.verified, created_at=c.created_at, last_used_at=c.last_used_at)


def _conn(c: ClientConnection) -> ConnectionRec:
    return ConnectionRec(id=c.id, label=c.label, family=c.family, mode=c.mode,
                         scopes=list(c.scopes), created_at=c.created_at,
                         oauth_client_id=c.oauth_client_id, mode_override=c.mode_override,
                         eval_run_id=c.eval_run_id, device_id=c.device_id,
                         upstream_allow=(list(c.upstream_allow)
                                         if c.upstream_allow is not None else None),
                         preset=c.preset,
                         last_used_at=c.last_used_at, last_ip=c.last_ip, revoked_at=c.revoked_at)


def _token(t: Token) -> TokenRec:
    return TokenRec(hash=t.hash, kind=t.kind, connection_id=t.client_connection_id,
                    resource=t.resource, scopes=list(t.scopes), created_at=t.created_at,
                    expires_at=t.expires_at, family_id=t.family_id, used_at=t.used_at,
                    revoked_at=t.revoked_at)


def _code(c: AuthCode) -> CodeRec:
    return CodeRec(code_hash=c.code_hash, oauth_client_id=c.oauth_client_id, owner_id=c.owner_id,
                   redirect_uri=c.redirect_uri, code_challenge=c.code_challenge,
                   resource=c.resource, scopes=list(c.scopes), client_label=c.client_label,
                   family=c.family, mode=c.mode, created_at=c.created_at,
                   expires_at=c.expires_at, used_at=c.used_at,
                   upstream_allow=(list(c.upstream_allow)
                                   if c.upstream_allow is not None else None))


class SqlAuthStore:
    def __init__(self, sessions: SessionSource) -> None:
        self._sessions = sessions  # lazy: the engine is created on first use

    def _s(self) -> AsyncSession:
        return self._sessions()()

    async def get_owner(self) -> OwnerRec | None:
        async with self._s() as s:
            o = (await s.execute(select(Owner).order_by(Owner.created_at).limit(1))).scalar()
            return _owner(o) if o else None

    async def create_owner(self, login: str, pw_hash: str, totp_enc: bytes | None) -> OwnerRec:
        async with self._s() as s:
            o = Owner(login=login, pw_hash=pw_hash, totp_secret_enc=totp_enc)
            s.add(o)
            await s.commit()
            return _owner(o)

    async def claim_totp_step(self, owner_id: uuid.UUID, step: int) -> bool:
        # Kept in the shared ``settings`` key/value table so no migration is needed; the
        # conditional upsert is atomic across workers.
        stmt = text(
            "INSERT INTO settings (key, value_json, updated_at) "
            "VALUES (:k, to_jsonb(CAST(:s AS bigint)), now()) "
            "ON CONFLICT (key) DO UPDATE SET value_json = EXCLUDED.value_json, "
            "updated_at = now() "
            "WHERE (settings.value_json #>> '{}')::bigint "
            "< (EXCLUDED.value_json #>> '{}')::bigint RETURNING key")
        async with self._s() as s:
            row = (await s.execute(stmt, {"k": f"auth.totp_last_step.{owner_id}",
                                          "s": step})).first()
            await s.commit()
            return row is not None

    async def get_client(self, client_id: str) -> ClientRec | None:
        async with self._s() as s:
            c = (await s.execute(select(OAuthClient).where(OAuthClient.client_id == client_id)
                                 )).scalar()
            return _client(c) if c else None

    async def save_client(self, rec: ClientRec) -> ClientRec:
        ins = insert(OAuthClient).values(
            id=rec.id, client_id=rec.client_id, kind=rec.kind, metadata_json=rec.metadata,
            verified=rec.verified, created_at=rec.created_at)
        stmt = ins.on_conflict_do_update(
            index_elements=[OAuthClient.client_id],
            set_={"metadata_json": ins.excluded.metadata_json,
                  "verified": ins.excluded.verified, "kind": ins.excluded.kind},
        ).returning(OAuthClient)
        async with self._s() as s:
            row = (await s.execute(stmt)).scalar_one()
            await s.commit()
            return _client(row)

    async def touch_client(self, rec_id: uuid.UUID, now: datetime) -> None:
        async with self._s() as s:
            await s.execute(update(OAuthClient).where(OAuthClient.id == rec_id)
                            .values(last_used_at=now))
            await s.commit()

    async def gc_clients(self, cutoff: datetime) -> int:
        dead = select(OAuthClient.id).where(
            OAuthClient.kind.in_(("dcr", "cimd")), OAuthClient.last_used_at.is_(None),
            OAuthClient.created_at < cutoff,
            ~exists().where(ClientConnection.oauth_client_id == OAuthClient.id))
        async with self._s() as s:
            ids = list((await s.execute(dead)).scalars())
            if not ids:
                return 0
            await s.execute(delete(AuthCode).where(AuthCode.oauth_client_id.in_(ids)))
            await s.execute(delete(OAuthClient).where(OAuthClient.id.in_(ids)))
            await s.commit()
            return len(ids)

    async def create_connection(self, rec: ConnectionRec) -> None:
        async with self._s() as s:
            s.add(ClientConnection(
                id=rec.id, oauth_client_id=rec.oauth_client_id, label=rec.label,
                family=rec.family, mode=rec.mode, mode_override=rec.mode_override,
                scopes=rec.scopes, eval_run_id=rec.eval_run_id, device_id=rec.device_id,
                upstream_allow=rec.upstream_allow, preset=rec.preset,
                created_at=rec.created_at))
            await s.commit()

    async def get_connection(self, conn_id: uuid.UUID) -> ConnectionRec | None:
        async with self._s() as s:
            c = await s.get(ClientConnection, conn_id)
            return _conn(c) if c else None

    async def list_connections(self) -> list[ConnectionRec]:
        async with self._s() as s:
            rows = (await s.execute(select(ClientConnection)
                                    .order_by(ClientConnection.created_at))).scalars()
            return [_conn(c) for c in rows]

    async def revoke_connection(self, conn_id: uuid.UUID, now: datetime) -> bool:
        async with self._s() as s:
            r = await s.execute(update(ClientConnection).where(ClientConnection.id == conn_id)
                                .values(revoked_at=func.coalesce(ClientConnection.revoked_at,
                                                                 now)))
            await s.execute(update(Token).where(Token.client_connection_id == conn_id,
                                                Token.revoked_at.is_(None))
                            .values(revoked_at=now))
            await s.commit()
            return bool(r.rowcount)  # type: ignore[attr-defined]

    async def touch_connection(self, conn_id: uuid.UUID, now: datetime, ip: str | None) -> None:
        values: dict[str, object] = {"last_used_at": now}
        if ip:
            values["last_ip"] = ip
        async with self._s() as s:
            await s.execute(update(ClientConnection).where(ClientConnection.id == conn_id)
                            .values(**values))
            await s.commit()

    async def insert_token(self, rec: TokenRec) -> None:
        async with self._s() as s:
            s.add(Token(hash=rec.hash, kind=rec.kind, client_connection_id=rec.connection_id,
                        family_id=rec.family_id, resource=rec.resource, scopes=rec.scopes,
                        created_at=rec.created_at, expires_at=rec.expires_at))
            await s.commit()

    async def get_token(self, h: bytes) -> TokenRec | None:
        async with self._s() as s:
            t = await s.get(Token, h)
            return _token(t) if t else None

    async def lookup_bearer(self, h: bytes) -> BearerRow | None:
        q = (select(Token, ClientConnection, OAuthClient.client_id)
             .join(ClientConnection, ClientConnection.id == Token.client_connection_id)
             .outerjoin(OAuthClient, OAuthClient.id == ClientConnection.oauth_client_id)
             .where(Token.hash == h))
        async with self._s() as s:
            row = (await s.execute(q)).first()
            if row is None:
                return None
            return BearerRow(token=_token(row[0]), connection=_conn(row[1]), client_id=row[2])

    async def token_expiry(self, conn_id: uuid.UUID) -> datetime | None:
        async with self._s() as s:
            return (await s.execute(select(func.max(Token.expires_at)).where(
                Token.client_connection_id == conn_id, Token.revoked_at.is_(None)))).scalar()

    async def consume_refresh(self, h: bytes, now: datetime) -> TokenRec | None:
        stmt = (update(Token)
                .where(and_(Token.hash == h, Token.kind == "refresh", Token.used_at.is_(None),
                            Token.revoked_at.is_(None)))
                .values(used_at=now).returning(Token))
        async with self._s() as s:
            t = (await s.execute(stmt)).scalar()
            await s.commit()
            return _token(t) if t else None

    async def revoke_token(self, h: bytes, now: datetime) -> None:
        async with self._s() as s:
            await s.execute(update(Token).where(Token.hash == h, Token.revoked_at.is_(None))
                            .values(revoked_at=now))
            await s.commit()

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int:
        async with self._s() as s:
            r = await s.execute(update(Token).where(Token.family_id == family_id,
                                                    Token.revoked_at.is_(None))
                                .values(revoked_at=now))
            await s.commit()
            return int(r.rowcount)  # type: ignore[attr-defined]

    async def insert_code(self, rec: CodeRec) -> None:
        async with self._s() as s:
            s.add(AuthCode(code_hash=rec.code_hash, oauth_client_id=rec.oauth_client_id,
                           owner_id=rec.owner_id, redirect_uri=rec.redirect_uri,
                           code_challenge=rec.code_challenge, code_challenge_method="S256",
                           resource=rec.resource, scopes=rec.scopes,
                           client_label=rec.client_label, family=rec.family, mode=rec.mode,
                           upstream_allow=rec.upstream_allow,
                           created_at=rec.created_at, expires_at=rec.expires_at))
            await s.commit()

    async def consume_code(self, h: bytes, now: datetime) -> tuple[CodeRec | None, bool]:
        stmt = (update(AuthCode).where(AuthCode.code_hash == h, AuthCode.used_at.is_(None))
                .values(used_at=now).returning(AuthCode))
        async with self._s() as s:
            c = (await s.execute(stmt)).scalar()
            await s.commit()
            if c is not None:
                return _code(c), True
            old = await s.get(AuthCode, h)
            return (_code(old) if old else None), False

    async def delete_expired_codes(self, now: datetime) -> int:
        async with self._s() as s:
            r = await s.execute(delete(AuthCode).where(AuthCode.expires_at < now))
            await s.commit()
            return int(r.rowcount)  # type: ignore[attr-defined]

    async def log_event(self, kind: str, *, ok: bool, ip: str | None = None,
                        client_id: str | None = None, detail: str | None = None) -> None:
        async with self._s() as s:
            s.add(AuthEvent(kind=kind, ok=ok, ip=ip,
                            client_id=scrub(client_id)[:500] if client_id else None,
                            detail_scrubbed=scrub(detail)[:1000] if detail else None))
            await s.commit()
