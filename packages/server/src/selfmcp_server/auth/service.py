"""Token issuing, exchange, rotation and revocation (ARCH §5.2). Transport-free."""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from selfmcp_core.clock import Clock
from selfmcp_core.contracts import ClientFamily, Mode, Principal
from selfmcp_core.settings import Settings
from selfmcp_server.auth import scopes as sc
from selfmcp_server.auth.cimd import CimdFetcher
from selfmcp_server.auth.clients import ClientInfo, ClientRegistry
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.auth.crypto import (
    ServerKey,
    new_secret,
    new_token,
    parse_duration,
    pkce_ok,
    token_hash,
)
from selfmcp_server.auth.owner import OwnerAuth
from selfmcp_server.auth.ratelimit import Limits
from selfmcp_server.auth.records import BearerRow, CodeRec, ConnectionRec, OwnerRec, TokenRec
from selfmcp_server.auth.store import AuthStore

log = logging.getLogger(__name__)
MODES: tuple[Mode, ...] = ("full", "compact")
FAMILIES: tuple[ClientFamily, ...] = ("claude-code", "claude-web", "codex", "other")


class OAuthError(Exception):
    """RFC 6749 §5.2 error. ``status`` 400 unless noted."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error, self.description, self.status = error, description, status


@dataclass(frozen=True)
class IssuedStatic:
    token: str
    connection: ConnectionRec
    expires_at: datetime


def canonical_resource(value: str) -> str:
    return value.rstrip("/")


def connection_id_for_code(code_hash: bytes) -> uuid.UUID:
    """The connection an authorization code creates has an id derived from the code hash,
    so a replayed code can find and revoke it without storing a back-reference."""
    return uuid.UUID(bytes=hashlib.sha256(b"selfmcp-code-conn\0" + code_hash).digest()[:16],
                     version=4)


def default_mode(family: str) -> Mode:
    return "full" if family == "claude-code" else "compact"


class AuthService:
    def __init__(self, settings: Settings, config: AuthConfig, store: AuthStore, clock: Clock,
                 *, fetcher: CimdFetcher | None = None) -> None:
        self.settings, self.config, self.store, self.clock = settings, config, store, clock
        self.key = ServerKey(config.server_key_file or settings.secrets_dir / "server.key")
        self.clients = ClientRegistry(store, fetcher or CimdFetcher(config), config, clock)
        self.owner = OwnerAuth(store, self.key, config, clock)
        # ``auth.passkeys.Passkeys``, set by the approvals module when it is on: the MCP
        # sign-in page then offers the owner's passkey first (ADR 0108)
        self.passkeys: Any = None
        self.limits = Limits(
            dcr_per_hour=config.dcr_per_ip_per_hour, login_max=config.login_per_ip_max,
            login_window_s=config.login_window_s, lockout_after=config.lockout_after,
            lockout_base_s=config.lockout_base_s, lockout_max_s=config.lockout_max_s,
            token_per_min=config.token_per_ip_per_min,
            login_concurrency=config.login_concurrency, clock=clock)

    # ---- identifiers
    @property
    def issuer(self) -> str:
        return self.settings.public_url.rstrip("/")

    @property
    def resource(self) -> str:
        return canonical_resource(self.settings.resource_uri)

    def resource_ok(self, value: str | None) -> bool:
        return value is None or canonical_resource(value) == self.resource

    # ---- static tokens (ARCH §5.2: mandatory expiry, default 90 d, max 365 d)
    async def create_static_token(self, *, label: str, mode: str = "compact",
                                  expires: str | None = None, family: str = "other",
                                  preset: str = "full", eval_run_id: str | None = None,
                                  device_id: uuid.UUID | None = None,
                                  upstream_allow: list[str] | None = None,
                                  custom_scopes: list[str] | None = None) -> IssuedStatic:
        label = label.strip()
        if not label or len(label) > 80:
            raise ValueError("label is required (at most 80 characters)")
        if mode not in MODES:
            raise ValueError(f"mode must be one of {list(MODES)}")
        if family not in FAMILIES:
            raise ValueError(f"family must be one of {list(FAMILIES)}")
        ttl = parse_duration(expires or self.config.static_default_ttl)
        if ttl <= timedelta(0):
            raise ValueError("expiry must be positive")
        if ttl > timedelta(days=self.config.static_max_days):
            raise ValueError(f"expiry may not exceed {self.config.static_max_days}d")
        scopes = sc.consent_scopes(preset, custom_scopes or ())  # custom: picked scopes
        upstream_allow = sc.parse_upstream_allow(upstream_allow)
        now = self.clock.now()
        conn = ConnectionRec(id=uuid.uuid4(), label=label, family=family, mode=mode,
                             scopes=sorted(scopes), created_at=now, eval_run_id=eval_run_id,
                             device_id=device_id, preset=preset,
                             upstream_allow=upstream_allow)
        raw = new_token("static")
        await self.store.create_connection(conn)
        await self.store.insert_token(TokenRec(
            hash=token_hash(raw), kind="static", connection_id=conn.id, resource=self.resource,
            scopes=sorted(scopes), created_at=now, expires_at=now + ttl))
        await self.store.log_event("static_token_create", ok=True, detail=f"conn={conn.id}")
        return IssuedStatic(token=raw, connection=conn, expires_at=now + ttl)

    async def revoke_connection(self, conn_id: uuid.UUID) -> bool:
        ok = await self.store.revoke_connection(conn_id, self.clock.now())
        await self.store.log_event("connection_revoke", ok=ok, detail=f"conn={conn_id}")
        return ok

    # ---- bearer verification
    async def lookup(self, raw: str, *, ip: str | None = None) -> BearerRow | None:
        if not raw.startswith(("smcp_st_", "smcp_at_")):
            return None
        row = await self.store.lookup_bearer(token_hash(raw))
        if row is None:
            return None
        tok, conn, now = row.token, row.connection, self.clock.now()
        if tok.kind not in ("static", "access") or tok.revoked_at or conn.revoked_at:
            return None
        if now >= tok.expires_at or canonical_resource(tok.resource) != self.resource:
            return None
        last = conn.last_used_at
        if last is None or now - last >= timedelta(seconds=self.config.touch_interval_s):
            try:
                await self.store.touch_connection(conn.id, now, ip)
            except Exception:  # bookkeeping must never fail a request
                log.warning("touch_connection failed", exc_info=True)
        return row

    access: Any = None  # ADR 0099: ``AccessRules`` (set by ``auth.register``), or None

    def principal(self, row: BearerRow) -> Principal:
        conn, tok = row.connection, row.token
        mode = conn.mode_override or conn.mode
        modes: tuple[tuple[str, str], ...] = ()
        if self.access is not None:
            try:
                modes = self.access.modes_for(conn.device_id, conn.id)
            except Exception:  # a broken rules file must not lock the owner out
                log.warning("access rules unreadable", exc_info=True)
        return Principal(
            connection_id=conn.id,
            client_family=conn.family if conn.family in FAMILIES else "other",
            client_label=conn.label, mode=mode if mode in MODES else "compact",
            scopes=frozenset(tok.scopes),
            token_kind="static" if tok.kind == "static" else "oauth",
            eval_run_id=conn.eval_run_id, device_id=conn.device_id,
            upstream_allow=(frozenset(conn.upstream_allow)
                            if conn.upstream_allow is not None else None),
            upstream_modes=modes)

    # ---- authorization codes
    async def issue_code(self, *, client: ClientInfo, owner: OwnerRec, redirect_uri: str,
                         code_challenge: str, resource: str, scopes: frozenset[str],
                         label: str, mode: str,
                         upstream_allow: list[str] | None = None) -> str:
        now = self.clock.now()
        code = new_secret(32)
        await self.store.delete_expired_codes(now - timedelta(minutes=10))
        await self.store.insert_code(CodeRec(
            code_hash=token_hash(code), oauth_client_id=client.rec_id, owner_id=owner.id,
            redirect_uri=redirect_uri, code_challenge=code_challenge, resource=resource,
            scopes=sorted(scopes), client_label=label, family=client.family, mode=mode,
            created_at=now, expires_at=now + timedelta(seconds=self.config.code_ttl_s),
            upstream_allow=sc.parse_upstream_allow(upstream_allow)))
        return code

    async def authenticate_client(self, client_id: str | None,
                                  secret: str | None) -> ClientInfo:
        if not client_id:
            raise OAuthError("invalid_client", "client_id is required", 401)
        client = await self.clients.get(client_id, fetch=False)
        if client is None or not client.check_secret(secret):
            raise OAuthError("invalid_client", "unknown client or bad credentials", 401)
        return client

    async def _pair(self, conn_id: uuid.UUID, family_id: uuid.UUID,
                    scopes: frozenset[str], now: datetime) -> dict[str, Any]:
        access, refresh = new_token("access"), new_token("refresh")
        for raw, kind, ttl in ((access, "access", self.config.access_ttl_s),
                               (refresh, "refresh", self.config.refresh_ttl_s)):
            await self.store.insert_token(TokenRec(
                hash=token_hash(raw), kind=kind, connection_id=conn_id, family_id=family_id,
                resource=self.resource, scopes=sorted(scopes), created_at=now,
                expires_at=now + timedelta(seconds=ttl)))
        return {"access_token": access, "token_type": "Bearer",
                "expires_in": self.config.access_ttl_s, "refresh_token": refresh,
                "scope": sc.render(scopes)}

    async def exchange_code(self, client: ClientInfo, *, code: str, code_verifier: str | None,
                            redirect_uri: str | None, resource: str | None) -> dict[str, Any]:
        now = self.clock.now()
        h = token_hash(code)
        rec, fresh = await self.store.consume_code(h, now)
        if rec is not None and not fresh:
            # RFC 6749 §4.1.2 / OAuth 2.1: a replayed code means it may have leaked, so the
            # grant made from it (if any) is revoked.
            conn_id = connection_id_for_code(h)
            revoked = await self.store.revoke_connection(conn_id, now)
            await self.store.log_event("code_reuse", ok=False, client_id=client.client_id,
                                       detail=f"conn={conn_id}" if revoked else None)
            raise OAuthError("invalid_grant", "authorization code already used")
        if rec is None or rec.oauth_client_id != client.rec_id:
            raise OAuthError("invalid_grant", "unknown authorization code")
        if now >= rec.expires_at:
            raise OAuthError("invalid_grant", "authorization code expired")
        if redirect_uri is not None and redirect_uri != rec.redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri does not match")
        if not code_verifier or not pkce_ok(code_verifier, rec.code_challenge):
            raise OAuthError("invalid_grant", "PKCE verification failed")
        if not self.resource_ok(resource) or canonical_resource(rec.resource) != self.resource:
            raise OAuthError("invalid_target", "resource is not this server")
        conn = ConnectionRec(id=connection_id_for_code(h), label=rec.client_label,
                             family=rec.family,
                             mode=rec.mode, scopes=list(rec.scopes), created_at=now,
                             oauth_client_id=client.rec_id,
                             preset=sc.preset_of(rec.scopes),
                             upstream_allow=rec.upstream_allow)
        await self.store.create_connection(conn)
        await self.store.touch_client(client.rec_id, now)
        body = await self._pair(conn.id, uuid.uuid4(), frozenset(rec.scopes), now)
        await self.store.log_event("grant", ok=True, client_id=client.client_id,
                                   detail=f"conn={conn.id}")
        return body

    async def refresh(self, client: ClientInfo, *, refresh_token: str, scope: str | None,
                      resource: str | None) -> dict[str, Any]:
        now, h = self.clock.now(), token_hash(refresh_token)
        rec = await self.store.get_token(h)
        if rec is None or rec.kind != "refresh":
            raise OAuthError("invalid_grant", "unknown refresh token")
        conn = await self.store.get_connection(rec.connection_id)
        if conn is None or conn.oauth_client_id != client.rec_id:
            raise OAuthError("invalid_grant", "refresh token was not issued to this client")
        if rec.used_at is not None or rec.revoked_at is not None or conn.revoked_at is not None:
            await self._reuse(rec, client)
        if now >= rec.expires_at:
            raise OAuthError("invalid_grant", "refresh token expired")
        if not self.resource_ok(resource):
            raise OAuthError("invalid_target", "resource is not this server")
        try:
            scopes = sc.grant(frozenset(rec.scopes), sc.parse(scope))
        except sc.ScopeError as exc:
            raise OAuthError("invalid_scope", str(exc)) from exc
        if await self.store.consume_refresh(h, now) is None:  # lost a race = reuse
            await self._reuse(rec, client)
        assert rec.family_id is not None
        await self.store.touch_client(client.rec_id, now)
        return await self._pair(rec.connection_id, rec.family_id, scopes, now)

    async def _reuse(self, rec: TokenRec, client: ClientInfo) -> None:
        """Refresh token replay ⇒ the whole family and its connection are revoked."""
        now = self.clock.now()
        if rec.family_id is not None and rec.revoked_at is None:
            await self.store.revoke_family(rec.family_id, now)
            await self.store.revoke_connection(rec.connection_id, now)
            await self.store.log_event("refresh_reuse", ok=False, client_id=client.client_id,
                                       detail=f"conn={rec.connection_id}")
        raise OAuthError("invalid_grant", "refresh token is no longer valid")

    async def revoke(self, client: ClientInfo, token: str) -> None:
        """RFC 7009: silent for unknown tokens or tokens of other clients."""
        rec = await self.store.get_token(token_hash(token))
        if rec is None or rec.kind == "static":
            return
        conn = await self.store.get_connection(rec.connection_id)
        if conn is None or conn.oauth_client_id != client.rec_id:
            return
        now = self.clock.now()
        if rec.kind == "refresh" and rec.family_id is not None:
            await self.store.revoke_family(rec.family_id, now)
            await self.store.revoke_connection(rec.connection_id, now)
        else:
            await self.store.revoke_token(rec.hash, now)
        await self.store.log_event("revoke", ok=True, client_id=client.client_id,
                                   detail=f"conn={rec.connection_id}")
