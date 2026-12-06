"""Guest sign-in and guest tokens for share links (WS-Auth; ARCH §15A.2; ADR 0088 #4, #5, #14).

A share link may require login (``ShareLink.require_login``). Then ``/s/<token>`` answers
401 with protected-resource metadata, and the guest's client runs OAuth 2.1 against an
authorization server that lives **under the link** (``/s/<token>/oauth/*``). The guest front
resolves the path token to the link before any of this code runs, so nothing here ever
sees, stores or logs a link token: rows and events carry the link id only (G9).

Sign-in is an 8-digit one-time code mailed through the system mail account and typed in
the browser that started the flow (a ``__Host-`` cookie + the signed OAuth transaction):
clicking anything in the mail completes nothing (G24). Codes, tokens and e-mail addresses
are stored as hashes (``code_hash``, ``guest_token.hash``, ``email_digest``); the
address itself is kept on the ``guest`` row for the owner only.

Guest tokens (``smcp_gat_``/``smcp_grt_``) live in ``guest_token``, never in ``token``:
owner endpoints cannot verify them, and the guest front never reads owner credentials
(G7). Access 1 h, refresh 7 d sliding with reuse detection, never past the link's expiry.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import secrets
import smtplib
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from selfmcp_core.brand import brand_page
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.auth import Principal, guest_principal_id
from selfmcp_core.contracts.spaces import (
    GUEST_ACCESS_TTL,
    GUEST_REFRESH_TTL,
    GUEST_TOKEN_PREFIXES,
    LOGIN_CODE_ATTEMPTS,
    LOGIN_CODE_TTL,
    LOGIN_COOKIE,
    LOGIN_MAIL_LIMITS,
    LoginMailer,
    ShareLink,
    code_hash,
    email_allowed,
    email_digest,
    login_mail_text,
    new_login_code,
    normalize_email,
    safe_display_name,
)
from selfmcp_core.scrub import scrub
from selfmcp_server.auth.crypto import b64url, pkce_ok, valid_challenge

log = logging.getLogger(__name__)

ACCESS_PREFIX, REFRESH_PREFIX = GUEST_TOKEN_PREFIXES
GUEST_SCOPE = "guest"
AUTH_CODE_TTL = timedelta(minutes=2)
TXN_TTL = timedelta(minutes=15)
DEV_LOGIN_COOKIE = "selfmcp-guest-login"  # plain-http dev servers cannot set __Host-
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class GuestMailSettings(BaseSettings):
    """System mail account for guest sign-in codes (``SELFMCP_GUEST_MAIL_*``). Without a
    host, links that require login cannot be signed in to (the page says so)."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_GUEST_MAIL_", extra="ignore")

    host: str = ""
    port: int = 587
    starttls: bool = True
    ssl: bool = False
    user: str = ""
    password_file: str = ""  # never the password itself in the environment
    sender: str = ""
    timeout_s: float = 15.0


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class GuestRecord:
    id: uuid.UUID
    link_id: uuid.UUID
    email_hash: str | None  # None = the link's anonymous guest
    display_name: str | None
    verified: bool


@dataclass(frozen=True)
class LoginRecord:
    id: uuid.UUID
    link_id: uuid.UUID
    email_hash: str
    code_hash: bytes
    browser_hash: bytes
    state_hash: bytes
    ip: str | None  # keyed digest of the address, never the address
    created_at: datetime
    expires_at: datetime
    attempts: int = 0
    used_at: datetime | None = None


@dataclass(frozen=True)
class GuestTokenRecord:
    hash: bytes
    kind: str  # access|refresh
    link_id: uuid.UUID
    guest_id: uuid.UUID
    family_id: uuid.UUID
    expires_at: datetime
    used_at: datetime | None = None
    revoked_at: datetime | None = None


class GuestStore(Protocol):
    async def anonymous_guest(self, link_id: uuid.UUID) -> GuestRecord: ...
    async def verified_guest(self, link_id: uuid.UUID, email_hash: str, email: str,
                             display_name: str | None) -> GuestRecord: ...
    async def get_guest(self, guest_id: uuid.UUID) -> GuestRecord | None: ...
    async def touch_guest(self, guest_id: uuid.UUID, now: datetime) -> None: ...
    async def add_login(self, rec: LoginRecord) -> None: ...
    async def get_login(self, login_id: uuid.UUID) -> LoginRecord | None: ...
    async def bump_attempts(self, login_id: uuid.UUID) -> int: ...
    async def use_login(self, login_id: uuid.UUID, now: datetime) -> bool: ...
    async def count_logins(self, *, since: datetime, link_id: uuid.UUID | None = None,
                           email_hash: str | None = None, ip: str | None = None) -> int: ...
    async def add_token(self, rec: GuestTokenRecord) -> None: ...
    async def get_token(self, token_hash: bytes) -> GuestTokenRecord | None: ...
    async def use_token(self, token_hash: bytes, now: datetime) -> bool: ...
    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int: ...
    async def revoke_link(self, link_id: uuid.UUID, now: datetime) -> int: ...
    async def event(self, kind: str, ok: bool, *, ip: str | None, detail: str) -> None: ...


@dataclass
class MemoryGuestStore:
    """``GuestStore`` in memory (fakes, unit tests; refused in prod by the front)."""

    guests: dict[uuid.UUID, GuestRecord] = field(default_factory=dict)
    emails: dict[uuid.UUID, str] = field(default_factory=dict)
    logins: dict[uuid.UUID, LoginRecord] = field(default_factory=dict)
    tokens: dict[bytes, GuestTokenRecord] = field(default_factory=dict)
    events: list[tuple[str, bool, str | None, str]] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def anonymous_guest(self, link_id: uuid.UUID) -> GuestRecord:
        async with self._lock:
            for g in self.guests.values():
                if g.link_id == link_id and g.email_hash is None:
                    return g
            g = GuestRecord(uuid.uuid4(), link_id, None, None, False)
            self.guests[g.id] = g
            return g

    async def verified_guest(self, link_id: uuid.UUID, email_hash: str, email: str,
                             display_name: str | None) -> GuestRecord:
        async with self._lock:
            for g in self.guests.values():
                if g.link_id == link_id and g.email_hash == email_hash:
                    g2 = replace(g, verified=True,
                                 display_name=display_name or g.display_name)
                    self.guests[g.id] = g2
                    return g2
            g = GuestRecord(uuid.uuid4(), link_id, email_hash, display_name, True)
            self.guests[g.id] = g
            self.emails[g.id] = email
            return g

    async def get_guest(self, guest_id: uuid.UUID) -> GuestRecord | None:
        return self.guests.get(guest_id)

    async def touch_guest(self, guest_id: uuid.UUID, now: datetime) -> None:
        return None

    async def add_login(self, rec: LoginRecord) -> None:
        self.logins[rec.id] = rec

    async def get_login(self, login_id: uuid.UUID) -> LoginRecord | None:
        return self.logins.get(login_id)

    async def bump_attempts(self, login_id: uuid.UUID) -> int:
        rec = self.logins[login_id]
        self.logins[login_id] = replace(rec, attempts=rec.attempts + 1)
        return rec.attempts + 1

    async def use_login(self, login_id: uuid.UUID, now: datetime) -> bool:
        async with self._lock:
            rec = self.logins.get(login_id)
            if rec is None or rec.used_at is not None:
                return False
            self.logins[login_id] = replace(rec, used_at=now)
            return True

    async def count_logins(self, *, since: datetime, link_id: uuid.UUID | None = None,
                           email_hash: str | None = None, ip: str | None = None) -> int:
        return sum(1 for r in self.logins.values() if r.created_at >= since
                   and (link_id is None or r.link_id == link_id)
                   and (email_hash is None or r.email_hash == email_hash)
                   and (ip is None or r.ip == ip))

    async def add_token(self, rec: GuestTokenRecord) -> None:
        self.tokens[rec.hash] = rec

    async def get_token(self, token_hash: bytes) -> GuestTokenRecord | None:
        return self.tokens.get(token_hash)

    async def use_token(self, token_hash: bytes, now: datetime) -> bool:
        async with self._lock:
            rec = self.tokens.get(token_hash)
            if rec is None or rec.used_at is not None:
                return False
            self.tokens[token_hash] = replace(rec, used_at=now)
            return True

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int:
        n = 0
        for h, r in list(self.tokens.items()):
            if r.family_id == family_id and r.revoked_at is None:
                self.tokens[h] = replace(r, revoked_at=now)
                n += 1
        return n

    async def revoke_link(self, link_id: uuid.UUID, now: datetime) -> int:
        n = 0
        for h, r in list(self.tokens.items()):
            if r.link_id == link_id and r.revoked_at is None:
                self.tokens[h] = replace(r, revoked_at=now)
                n += 1
        return n

    async def event(self, kind: str, ok: bool, *, ip: str | None, detail: str) -> None:
        self.events.append((kind, ok, ip, detail))


SessionSource = Callable[[], async_sessionmaker[AsyncSession]]


class SqlGuestStore:
    """``GuestStore`` over ``guest``, ``guest_login``, ``guest_token`` and ``auth_event``."""

    def __init__(self, sessions: SessionSource) -> None:
        self._sessions = sessions

    def _s(self) -> AsyncSession:
        return self._sessions()()

    @staticmethod
    def _guest(r: Any) -> GuestRecord:
        return GuestRecord(r.id, r.link_id, r.email_hash, r.display_name, bool(r.verified))

    @staticmethod
    def _login(r: Any) -> LoginRecord:
        return LoginRecord(r.id, r.link_id, r.email_hash, bytes(r.code_hash),
                           bytes(r.browser_hash), bytes(r.state_hash), r.ip, r.created_at,
                           r.expires_at, int(r.attempts), r.used_at)

    @staticmethod
    def _token(r: Any) -> GuestTokenRecord:
        return GuestTokenRecord(bytes(r.hash), r.kind, r.link_id, r.guest_id, r.family_id,
                                r.expires_at, r.used_at, r.revoked_at)

    async def anonymous_guest(self, link_id: uuid.UUID) -> GuestRecord:
        from selfmcp_core.db.models.spaces import GuestRow

        async with self._s() as s, s.begin():
            # one anonymous guest per link (G25); the advisory lock serialises creation
            await s.execute(select(func.pg_advisory_xact_lock(
                int.from_bytes(link_id.bytes[:8], "big", signed=True))))
            row = (await s.execute(select(GuestRow).where(
                GuestRow.link_id == link_id, GuestRow.email_hash.is_(None))
                .order_by(GuestRow.created_at).limit(1))).scalar_one_or_none()
            if row is None:
                row = GuestRow(id=uuid.uuid4(), link_id=link_id, verified=False)
                s.add(row)
                await s.flush()
            return self._guest(row)

    async def verified_guest(self, link_id: uuid.UUID, email_hash: str, email: str,
                             display_name: str | None) -> GuestRecord:
        from sqlalchemy.dialects.postgresql import insert

        from selfmcp_core.db.models.spaces import GuestRow

        async with self._s() as s, s.begin():
            stmt = insert(GuestRow).values(
                id=uuid.uuid4(), link_id=link_id, email_hash=email_hash, email=email,
                display_name=display_name, verified=True)
            stmt = stmt.on_conflict_do_update(
                index_elements=["link_id", "email_hash"],
                set_={"verified": True,
                      "display_name": func.coalesce(stmt.excluded.display_name,
                                                    GuestRow.display_name)})
            await s.execute(stmt)
            row = (await s.execute(select(GuestRow).where(
                GuestRow.link_id == link_id, GuestRow.email_hash == email_hash))).scalar_one()
            return self._guest(row)

    async def get_guest(self, guest_id: uuid.UUID) -> GuestRecord | None:
        from selfmcp_core.db.models.spaces import GuestRow

        async with self._s() as s:
            row = await s.get(GuestRow, guest_id)
            return self._guest(row) if row is not None else None

    async def touch_guest(self, guest_id: uuid.UUID, now: datetime) -> None:
        from selfmcp_core.db.models.spaces import GuestRow

        async with self._s() as s, s.begin():
            await s.execute(update(GuestRow).where(GuestRow.id == guest_id)
                            .values(last_seen_at=now))

    async def add_login(self, rec: LoginRecord) -> None:
        from selfmcp_core.db.models.spaces import GuestLoginRow

        async with self._s() as s, s.begin():
            s.add(GuestLoginRow(id=rec.id, link_id=rec.link_id, email_hash=rec.email_hash,
                                code_hash=rec.code_hash, browser_hash=rec.browser_hash,
                                state_hash=rec.state_hash, attempts=rec.attempts, ip=rec.ip,
                                created_at=rec.created_at, expires_at=rec.expires_at))

    async def get_login(self, login_id: uuid.UUID) -> LoginRecord | None:
        from selfmcp_core.db.models.spaces import GuestLoginRow

        async with self._s() as s:
            row = await s.get(GuestLoginRow, login_id)
            return self._login(row) if row is not None else None

    async def bump_attempts(self, login_id: uuid.UUID) -> int:
        from selfmcp_core.db.models.spaces import GuestLoginRow

        async with self._s() as s, s.begin():
            got = (await s.execute(update(GuestLoginRow).where(GuestLoginRow.id == login_id)
                                   .values(attempts=GuestLoginRow.attempts + 1)
                                   .returning(GuestLoginRow.attempts))).scalar_one_or_none()
            return int(got or 0)

    async def use_login(self, login_id: uuid.UUID, now: datetime) -> bool:
        from selfmcp_core.db.models.spaces import GuestLoginRow

        async with self._s() as s, s.begin():
            res = await s.execute(update(GuestLoginRow).where(
                GuestLoginRow.id == login_id, GuestLoginRow.used_at.is_(None))
                .values(used_at=now).returning(GuestLoginRow.id))
            return res.scalar_one_or_none() is not None

    async def count_logins(self, *, since: datetime, link_id: uuid.UUID | None = None,
                           email_hash: str | None = None, ip: str | None = None) -> int:
        from selfmcp_core.db.models.spaces import GuestLoginRow

        q = select(func.count()).select_from(GuestLoginRow).where(
            GuestLoginRow.created_at >= since)
        if link_id is not None:
            q = q.where(GuestLoginRow.link_id == link_id)
        if email_hash is not None:
            q = q.where(GuestLoginRow.email_hash == email_hash)
        if ip is not None:
            q = q.where(GuestLoginRow.ip == ip)
        async with self._s() as s:
            return int((await s.execute(q)).scalar_one())

    async def add_token(self, rec: GuestTokenRecord) -> None:
        from selfmcp_core.db.models.spaces import GuestToken

        async with self._s() as s, s.begin():
            s.add(GuestToken(hash=rec.hash, kind=rec.kind, link_id=rec.link_id,
                             guest_id=rec.guest_id, family_id=rec.family_id,
                             expires_at=rec.expires_at))

    async def get_token(self, token_hash: bytes) -> GuestTokenRecord | None:
        from selfmcp_core.db.models.spaces import GuestToken

        async with self._s() as s:
            row = await s.get(GuestToken, token_hash)
            return self._token(row) if row is not None else None

    async def use_token(self, token_hash: bytes, now: datetime) -> bool:
        from selfmcp_core.db.models.spaces import GuestToken

        async with self._s() as s, s.begin():
            res = await s.execute(update(GuestToken).where(
                GuestToken.hash == token_hash, GuestToken.used_at.is_(None))
                .values(used_at=now).returning(GuestToken.hash))
            return res.scalar_one_or_none() is not None

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> int:
        from selfmcp_core.db.models.spaces import GuestToken

        async with self._s() as s, s.begin():
            res = await s.execute(update(GuestToken).where(
                GuestToken.family_id == family_id, GuestToken.revoked_at.is_(None))
                .values(revoked_at=now).returning(GuestToken.hash))
            return len(res.all())

    async def revoke_link(self, link_id: uuid.UUID, now: datetime) -> int:
        from selfmcp_core.db.models.spaces import GuestToken

        async with self._s() as s, s.begin():
            res = await s.execute(update(GuestToken).where(
                GuestToken.link_id == link_id, GuestToken.revoked_at.is_(None))
                .values(revoked_at=now).returning(GuestToken.hash))
            return len(res.all())

    async def event(self, kind: str, ok: bool, *, ip: str | None, detail: str) -> None:
        from selfmcp_core.db.models.auth import AuthEvent

        try:
            async with self._s() as s, s.begin():
                s.add(AuthEvent(kind=kind, ok=ok, ip=ip, client_id=None,
                                detail_scrubbed=scrub(detail)[:500]))
        except Exception:  # an audit row never fails a sign-in
            log.warning("guest auth event not stored", exc_info=True)


# ------------------------------------------------------------------ mail


class SmtpLoginMailer:
    """``LoginMailer`` over the system mail account (stdlib ``smtplib`` in a thread)."""

    def __init__(self, settings: GuestMailSettings) -> None:
        self.settings = settings

    @property
    def configured(self) -> bool:
        return bool(self.settings.host and self.settings.sender)

    def _password(self) -> str:
        path = self.settings.password_file
        if not path:
            return ""
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()

    def _send(self, to: str, subject: str, body: str) -> None:
        st = self.settings
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = st.sender, to, subject
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(body)
        ctx = ssl.create_default_context()
        # EHLO names the sender's domain: smtplib's default asks socket.getfqdn(), which
        # can block for tens of seconds on a host without reverse DNS (macOS runners)
        helo = parseaddr(st.sender)[1].rpartition("@")[2] or "localhost"
        smtp: smtplib.SMTP = (smtplib.SMTP_SSL(st.host, st.port, local_hostname=helo,
                                               timeout=st.timeout_s, context=ctx) if st.ssl
                              else smtplib.SMTP(st.host, st.port, local_hostname=helo,
                                                timeout=st.timeout_s))
        with smtp:
            if st.starttls and not st.ssl:
                smtp.starttls(context=ctx)
            if st.user:
                smtp.login(st.user, self._password())
            smtp.send_message(msg)

    async def send_code(self, to: str, subject: str, body: str) -> None:
        await asyncio.to_thread(self._send, to, subject, body)


# ------------------------------------------------------------------ service


class GuestAuthError(Exception):
    """OAuth error for the guest AS: ``code`` is the RFC 6749 error."""

    def __init__(self, code: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.code, self.description, self.status = code, description, status


class LoginRefused(Exception):
    """A sign-in step that shows a page to the guest (``message`` is fixed text)."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message, self.status = message, status


Signer = Any  # ``auth.crypto.ServerKey``-like: ``sign(dict) -> str``, ``unsign(str)``


def _sha(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def _loopback(host: str | None) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "[::1]")


def valid_redirect(uri: str) -> bool:
    """https anywhere, http only on loopback; no fragment, no credentials."""
    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if u.fragment or u.username or u.password or not u.netloc:
        return False
    if u.scheme == "https":
        return True
    return u.scheme == "http" and _loopback(u.hostname)


class GuestAuth:
    """Sign-in flows, guest tokens and request authentication for ``/s/<token>``."""

    def __init__(self, store: GuestStore, *, key: Signer,
                 log_key: bytes | Callable[[], bytes], mailer: LoginMailer | None,
                 clock: Clock = system_clock, https: bool = True,
                 anonymous_id: Callable[[uuid.UUID], Awaitable[uuid.UUID | None]] | None = None,
                 on_verified: Callable[[uuid.UUID, uuid.UUID], None] | None = None) -> None:
        """``anonymous_id``: the link's anonymous guest as the spaces service keeps it
        (one row per link, G25); ``on_verified``: tell an in-memory spaces repo about a
        guest verified here (Postgres shares the ``guest`` table)."""
        self.anonymous_id = anonymous_id
        self.on_verified = on_verified
        self.store = store
        self.key = key
        self._log_key = log_key
        self.mailer = mailer
        self.clock = clock
        self.https = https
        self._codes_used: dict[str, float] = {}  # auth-code jti -> expiry (one worker)

    @property
    def log_key(self) -> bytes:
        """HMAC key for e-mail and IP digests (derived lazily from the server key)."""
        if callable(self._log_key):
            self._log_key = self._log_key()
        return self._log_key

    @property
    def cookie_name(self) -> str:
        return LOGIN_COOKIE if self.https else DEV_LOGIN_COOKIE

    def digest(self, value: str) -> str:
        return hmac.new(self.log_key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    # ---- request authentication (the guest front calls this for every MCP request)
    async def principal_for(self, link: ShareLink, authorization: str | None) -> Principal | None:
        """The guest principal of this request, or None (401). A bearer value that is not
        a guest token (an owner token, anything else) is ignored, never verified (G7)."""
        raw = ""
        if authorization and authorization[:7].lower() == "bearer ":
            raw = authorization[7:].strip()
        if raw.startswith(ACCESS_PREFIX):
            guest = await self.verify_access(raw, link)
            if guest is not None:
                return self.principal(guest, link, oauth=True)
            return None  # a guest token that does not verify is never downgraded
        if link.require_login:
            return None
        gid = await self.anonymous_id(link.id) if self.anonymous_id is not None else None
        guest = (GuestRecord(gid, link.id, None, None, False) if gid is not None
                 else await self.store.anonymous_guest(link.id))
        return self.principal(guest, link, oauth=False)

    async def verify_access(self, raw: str, link: ShareLink) -> GuestRecord | None:
        rec = await self.store.get_token(hashlib.sha256(raw.encode()).digest())
        now = self.clock.now()
        if (rec is None or rec.kind != "access" or rec.revoked_at is not None
                or rec.expires_at <= now or rec.link_id != link.id):
            return None
        guest = await self.store.get_guest(rec.guest_id)
        if guest is None or guest.link_id != link.id:
            return None
        return guest

    @staticmethod
    def principal(guest: GuestRecord, link: ShareLink, *, oauth: bool = True) -> Principal:
        label = (safe_display_name(guest.display_name) if guest.verified else None) or \
            safe_display_name(link.label) or "guest"
        return Principal(connection_id=guest.id, client_family="other", client_label=label,
                         mode="compact", scopes=frozenset({GUEST_SCOPE}),
                         token_kind="oauth" if oauth else "static",
                         kind="guest", principal_id=guest_principal_id(guest.id),
                         space_id=link.space_id, link_id=link.id, client_verified=False)

    # ---- dynamic client registration (stateless, bound to the link)
    def register_client(self, link: ShareLink, meta: dict[str, Any]) -> dict[str, Any]:
        uris = meta.get("redirect_uris")
        if (not isinstance(uris, list) or not uris or len(uris) > 5
                or not all(isinstance(u, str) and len(u) < 500 and valid_redirect(u)
                           for u in uris)):
            raise GuestAuthError("invalid_redirect_uri",
                                 "redirect_uris: https, or http on loopback only")
        cid = "gc_" + self.key.sign({"k": "gcl", "lid": str(link.id), "ru": uris})
        return {"client_id": cid, "redirect_uris": uris, "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "client_name": "guest client"}

    def client_redirects(self, link: ShareLink, client_id: str | None) -> list[str] | None:
        if not client_id or not client_id.startswith("gc_"):
            return None
        data = self.key.unsign(client_id[3:])
        if not data or data.get("k") != "gcl" or data.get("lid") != str(link.id):
            return None
        uris = data.get("ru")
        return [u for u in uris if isinstance(u, str)] if isinstance(uris, list) else None

    # ---- step 1: the authorize request -> signed transaction
    def begin(self, link: ShareLink, q: dict[str, str], browser: str) -> str:
        redirects = self.client_redirects(link, q.get("client_id"))
        if redirects is None:
            raise LoginRefused("This sign-in link is not valid. Start again from your AI "
                               "client.")
        ru = q.get("redirect_uri") or (redirects[0] if len(redirects) == 1 else "")
        if ru not in redirects:
            raise LoginRefused("This sign-in link is not valid. Start again from your AI "
                               "client.")
        if q.get("response_type") != "code":
            raise GuestAuthError("unsupported_response_type", "response_type must be code")
        cc = q.get("code_challenge") or ""
        if q.get("code_challenge_method") != "S256" or not valid_challenge(cc):
            raise GuestAuthError("invalid_request", "PKCE with S256 is required")
        exp = int((self.clock.now() + TXN_TTL).timestamp())
        return str(self.key.sign({"k": "gtx", "lid": str(link.id), "cid": q["client_id"],
                                  "ru": ru, "cc": cc, "st": q.get("state") or "",
                                  "bh": b64url(_sha(browser)), "exp": exp}))

    def _txn(self, link: ShareLink, txn: str, browser: str | None) -> dict[str, Any]:
        data: dict[str, Any] | None = self.key.unsign(txn or "")
        if (not data or data.get("k") != "gtx" or data.get("lid") != str(link.id)
                or int(data.get("exp", 0)) < int(self.clock.now().timestamp())):
            raise LoginRefused("This sign-in page expired. Start again from your AI client.")
        if not browser or not hmac.compare_digest(str(data.get("bh")),
                                                  b64url(_sha(browser))):
            # G24: only the browser that started the flow can continue it
            raise LoginRefused("Finish signing in in the browser window where you started.",
                               403)
        return data

    # ---- step 2: e-mail address -> code mail
    async def send_code(self, link: ShareLink, txn: str, email: str, browser: str | None,
                        ip: str | None, *, space_title: str,
                        display_name: str | None = None) -> uuid.UUID:
        data = self._txn(link, txn, browser)
        addr = normalize_email(email or "")
        if addr is None:
            raise LoginRefused("That does not look like an e-mail address.")
        now = self.clock.now()
        eh = email_digest(self.log_key, addr)
        ipd = self.digest(ip) if ip else None
        detail = f"link={link.id} email={eh[:16]}"
        flow = uuid.uuid4()
        if not email_allowed(addr, link.allowed_emails):
            # Same page as a sent code: the allow-list is not an address oracle.
            await self.store.event("guest_login_refused", False, ip=ipd, detail=detail)
            return flow
        for name, (limit, window) in LOGIN_MAIL_LIMITS.items():
            kw: dict[str, Any] = {}
            if name.startswith("per_link"):
                kw["link_id"] = link.id
            elif name.startswith("per_address"):
                kw["email_hash"] = eh
            elif name.startswith("per_ip"):
                if ipd is None:
                    continue
                kw["ip"] = ipd
            if await self.store.count_logins(since=now - window, **kw) >= limit:
                await self.store.event("guest_login_limited", False, ip=ipd,
                                       detail=f"{detail} limit={name}")
                raise LoginRefused("Too many sign-in codes were requested. Try again later.",
                                   429)
        if self.mailer is None or not getattr(self.mailer, "configured", True):
            raise LoginRefused("This server cannot send sign-in codes yet. Ask the person "
                               "who shared the link.", 503)
        code = new_login_code()
        await self.store.add_login(LoginRecord(
            id=flow, link_id=link.id, email_hash=eh, code_hash=code_hash(code, flow),
            browser_hash=_sha(browser or ""), state_hash=_sha(str(data.get("st") or "")),
            ip=ipd, created_at=now, expires_at=now + LOGIN_CODE_TTL))
        subject, body = login_mail_text(space_title, code)
        try:
            await self.mailer.send_code(addr, subject, body)
        except Exception as exc:
            log.warning("guest sign-in mail failed", extra={"fields": {
                "error_code": type(exc).__name__}})
            await self.store.event("guest_login_mail_failed", False, ip=ipd, detail=detail)
            raise LoginRefused("The sign-in code could not be sent. Try again later.",
                               502) from None
        await self.store.event("guest_login_code_sent", True, ip=ipd, detail=detail)
        return flow

    # ---- step 3: code -> authorization code for the client
    async def check_code(self, link: ShareLink, txn: str, flow: str, code: str,
                         browser: str | None, *, email: str,
                         display_name: str | None = None) -> str:
        """Returns the redirect URL (client redirect with ``code`` and ``state``)."""
        data = self._txn(link, txn, browser)
        wrong = LoginRefused("That code is not right, or it expired. Request a new one.")
        try:
            flow_id = uuid.UUID(flow)
        except ValueError:
            raise wrong from None
        rec = await self.store.get_login(flow_id)
        now = self.clock.now()
        if (rec is None or rec.link_id != link.id or rec.used_at is not None
                or rec.expires_at <= now or rec.attempts >= LOGIN_CODE_ATTEMPTS
                or not hmac.compare_digest(rec.browser_hash, _sha(browser or ""))
                or not hmac.compare_digest(rec.state_hash, _sha(str(data.get("st") or "")))):
            raise wrong
        code = "".join(ch for ch in (code or "") if ch.isdigit())
        if not hmac.compare_digest(rec.code_hash, code_hash(code, flow_id)):
            await self.store.bump_attempts(flow_id)
            await self.store.event("guest_login_failed", False, ip=rec.ip,
                                   detail=f"link={link.id} email={rec.email_hash[:16]}")
            raise wrong
        if not await self.store.use_login(flow_id, now):
            raise wrong
        addr = normalize_email(email or "")
        if addr is None or email_digest(self.log_key, addr) != rec.email_hash:
            raise wrong
        guest = await self.store.verified_guest(link.id, rec.email_hash, addr,
                                                safe_display_name(display_name))
        if self.on_verified is not None:
            self.on_verified(guest.id, link.id)
        await self.store.event("guest_login_ok", True, ip=rec.ip,
                               detail=f"link={link.id} email={rec.email_hash[:16]}")
        exp = int((now + AUTH_CODE_TTL).timestamp())
        auth_code = self.key.sign({"k": "gac", "lid": str(link.id), "gid": str(guest.id),
                                   "cid": data["cid"], "ru": data["ru"], "cc": data["cc"],
                                   "exp": exp, "jti": secrets.token_urlsafe(12)})
        params = {"code": auth_code}
        if data.get("st"):
            params["state"] = str(data["st"])
        return with_params(str(data["ru"]), params)

    # ---- token endpoint
    async def token(self, link: ShareLink, form: dict[str, str]) -> dict[str, Any]:
        grant = form.get("grant_type")
        if grant == "authorization_code":
            return await self._exchange(link, form)
        if grant == "refresh_token":
            return await self._refresh(link, form.get("refresh_token") or "")
        raise GuestAuthError("unsupported_grant_type", "authorization_code or refresh_token")

    async def _exchange(self, link: ShareLink, form: dict[str, str]) -> dict[str, Any]:
        bad = GuestAuthError("invalid_grant", "the code is not valid")
        data = self.key.unsign(form.get("code") or "")
        now = self.clock.now()
        if (not data or data.get("k") != "gac" or data.get("lid") != str(link.id)
                or int(data.get("exp", 0)) < int(now.timestamp())):
            raise bad
        if form.get("client_id") and form["client_id"] != data.get("cid"):
            raise bad
        if form.get("redirect_uri") and form["redirect_uri"] != data.get("ru"):
            raise bad
        if not pkce_ok(form.get("code_verifier") or "", str(data.get("cc"))):
            raise bad
        jti = str(data.get("jti"))
        mono = time.monotonic()
        self._codes_used = {k: v for k, v in self._codes_used.items() if v > mono}
        if jti in self._codes_used:
            raise bad
        self._codes_used[jti] = mono + AUTH_CODE_TTL.total_seconds() + 5
        guest = await self.store.get_guest(uuid.UUID(str(data["gid"])))
        if guest is None or guest.link_id != link.id:
            raise bad
        return await self._issue(link, guest.id, uuid.uuid4())

    async def _refresh(self, link: ShareLink, raw: str) -> dict[str, Any]:
        bad = GuestAuthError("invalid_grant", "the refresh token is not valid")
        if not raw.startswith(REFRESH_PREFIX):
            raise bad
        h = hashlib.sha256(raw.encode()).digest()
        rec = await self.store.get_token(h)
        now = self.clock.now()
        if (rec is None or rec.kind != "refresh" or rec.link_id != link.id
                or rec.revoked_at is not None or rec.expires_at <= now):
            raise bad
        if not await self.store.use_token(h, now):
            # reuse of a rotated refresh token: the whole family dies (as for owners)
            await self.store.revoke_family(rec.family_id, now)
            await self.store.event("guest_refresh_reuse", False, ip=None,
                                   detail=f"link={link.id}")
            raise bad
        return await self._issue(link, rec.guest_id, rec.family_id)

    async def _issue(self, link: ShareLink, guest_id: uuid.UUID,
                     family: uuid.UUID) -> dict[str, Any]:
        now = self.clock.now()
        access_exp = min(now + GUEST_ACCESS_TTL, link.expires_at)
        refresh_exp = min(now + GUEST_REFRESH_TTL, link.expires_at)
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        for raw, kind, exp in ((access, "access", access_exp),
                               (refresh, "refresh", refresh_exp)):
            await self.store.add_token(GuestTokenRecord(
                hashlib.sha256(raw.encode()).digest(), kind, link.id, guest_id, family, exp))
        return {"access_token": access, "token_type": "Bearer",
                "expires_in": max(1, int((access_exp - now).total_seconds())),
                "refresh_token": refresh, "scope": GUEST_SCOPE}

    async def revoke_token(self, link: ShareLink, raw: str) -> None:
        rec = await self.store.get_token(hashlib.sha256((raw or "").encode()).digest())
        if rec is not None and rec.link_id == link.id:
            await self.store.revoke_family(rec.family_id, self.clock.now())


def with_params(uri: str, params: dict[str, str]) -> str:
    u = urlsplit(uri)
    query = (u.query + "&" if u.query else "") + urlencode(params)
    return urlunsplit((u.scheme, u.netloc, u.path, query, ""))


# ------------------------------------------------------------------ HTTP (under the link)

def resource_metadata_path(path_with_token: str) -> str:
    """RFC 9728 path-inserted PRM location for a resource path ``/s/<token>``."""
    return "/.well-known/oauth-protected-resource" + path_with_token


def as_metadata(issuer: str) -> dict[str, Any]:
    return {
        "issuer": issuer,
        "authorization_endpoint": issuer + "/oauth/authorize",
        "token_endpoint": issuer + "/oauth/token",
        "registration_endpoint": issuer + "/oauth/register",
        "revocation_endpoint": issuer + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [GUEST_SCOPE],
        "client_id_metadata_document_supported": False,
    }


def prm(resource: str) -> dict[str, Any]:
    return {"resource": resource, "authorization_servers": [resource],
            "scopes_supported": [GUEST_SCOPE], "bearer_methods_supported": ["header"]}


def _origin(uri: str) -> str:
    u = urlsplit(uri)
    return f"{u.scheme}://{u.netloc}"


def page(title: str, body: str, status: int = 200, *, https: bool,
         form_target: str | None = None) -> HTMLResponse:
    """A fixed sign-in page: no guest text except escaped values, no referrer (G1)."""
    form_action = "'self'" + (f" {_origin(form_target)}" if form_target else "")
    csp = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
           "frame-ancestors 'none'; "
           f"base-uri 'none'; form-action {form_action}")
    doc = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
           f"<title>{html.escape(title)}</title><style>body{{font:16px system-ui,sans-serif;"
           "max-width:28rem;margin:3rem auto;padding:0 1rem;color:#222;background:#fff}"
           "input,button{font:inherit;padding:.5rem;margin:.25rem 0;width:100%;"
           "box-sizing:border-box}@media (prefers-color-scheme:dark){body{background:#111;"
           "color:#eee}}</style></head><body>" + body + "</body></html>")
    doc = brand_page(doc)
    headers = {**NO_STORE, "Content-Security-Policy": csp, "X-Frame-Options": "DENY",
               "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return HTMLResponse(doc, status_code=status, headers=headers)


def _hidden(**kw: str) -> str:
    return "".join(f'<input type="hidden" name="{k}" value="{html.escape(v, quote=True)}">'
                   for k, v in kw.items())


def destination(redirect_uri: str | None) -> str:
    """Who receives the access this sign-in grants, as shown to the person signing in
    (G24: a forwarded authorize URL must not hand a guest token to someone else)."""
    try:
        host = urlsplit(redirect_uri or "").hostname or ""
    except ValueError:
        host = ""
    if not host:
        return "an unknown app"
    if _loopback(host):
        return "an app on this computer"
    return host[:120]


def _who_gets_access(redirect_uri: str | None) -> str:
    dest = html.escape(destination(redirect_uri))
    return (f'<p><strong>Access goes to: {dest}</strong>. Only continue if you started this '
            "sign-in yourself, from your own AI client, and you expect it to be at "
            f"{dest}. If someone sent you this page, close it.</p>")


def email_page(space_title: str, txn: str, *, https: bool, note: str = "",
               redirect_uri: str | None = None) -> HTMLResponse:
    title = html.escape(safe_display_name(space_title) or "a shared space")
    msg = f"<p>{html.escape(note)}</p>" if note else ""
    return page("Sign in", f"<h1>Sign in to &ldquo;{title}&rdquo;</h1>{msg}"
                + _who_gets_access(redirect_uri) +
                "<p>Enter your e-mail address. We will send you a one-time code.</p>"
                f'<form method="post">{_hidden(txn=txn, step="email")}'
                '<input name="email" type="email" required autocomplete="email" '
                'placeholder="you@example.com">'
                '<input name="name" maxlength="40" placeholder="Your name (optional)">'
                "<button>Send code</button></form>", https=https)


def code_page(txn: str, flow: str, email: str, name: str, *, https: bool,
              note: str = "", target: str | None = None) -> HTMLResponse:
    msg = f"<p>{html.escape(note)}</p>" if note else ""
    return page("Enter code", f"<h1>Check your mail</h1>{msg}"
                + _who_gets_access(target) +
                "<p>If this address may sign in, a code is on its way. Type it here, in "
                "this window. It works once, for 10 minutes.</p>"
                f'<form method="post">{_hidden(txn=txn, step="code", flow=flow, email=email,
                                                name=name)}'
                '<input name="code" inputmode="numeric" autocomplete="one-time-code" '
                'pattern="[0-9 ]{8,9}" required placeholder="8-digit code">'
                "<button>Sign in</button></form>", https=https, form_target=target)


def message_page(text: str, status: int, *, https: bool) -> HTMLResponse:
    return page("Sign in", f"<h1>Sign in</h1><p>{html.escape(text)}</p>", status, https=https)


def _same_origin(request: Request, public_url: str) -> bool:
    """Unsafe requests must come from our own pages (the owner AS guard, for guests)."""
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/") != _origin(public_url):
        return False
    site = request.headers.get("sec-fetch-site")
    return site in (None, "same-origin", "none")


def _oauth_error(exc: GuestAuthError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "error_description": exc.description},
                        status_code=exc.status, headers=NO_STORE)


async def handle(request: Request, rest: str, link: ShareLink, *, auth: GuestAuth,
                 issuer: str, public_url: str,
                 space_title: Callable[[], Awaitable[str]]) -> Response | None:
    """Serve ``/s/<token><rest>`` for the guest AS. ``issuer`` is the resource URL (with
    the token): it appears only in responses, never in logs. None = not an auth path."""
    method = request.method
    if rest in ("/.well-known/oauth-authorization-server",
                "/.well-known/openid-configuration") and method == "GET":
        return JSONResponse(as_metadata(issuer), headers=NO_STORE)
    if rest == "/.well-known/oauth-protected-resource" and method == "GET":
        return JSONResponse(prm(issuer), headers=NO_STORE)
    if rest == "/oauth/register" and method == "POST":
        try:
            meta = await request.json()
            if not isinstance(meta, dict):
                raise GuestAuthError("invalid_client_metadata", "a JSON object is required")
            return JSONResponse(auth.register_client(link, meta), status_code=201,
                                headers=NO_STORE)
        except GuestAuthError as exc:
            return _oauth_error(exc)
        except ValueError:
            return _oauth_error(GuestAuthError("invalid_client_metadata", "bad JSON"))
    if rest == "/oauth/token" and method == "POST":
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        try:
            return JSONResponse(await auth.token(link, form), headers=NO_STORE)
        except GuestAuthError as exc:
            return _oauth_error(exc)
    if rest == "/oauth/revoke" and method == "POST":
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        await auth.revoke_token(link, form.get("token") or "")
        return Response(status_code=200, headers=NO_STORE)
    if rest == "/oauth/authorize":
        return await _authorize(request, link, auth=auth, public_url=public_url,
                                space_title=space_title)
    return None


async def _authorize(request: Request, link: ShareLink, *, auth: GuestAuth, public_url: str,
                     space_title: Callable[[], Awaitable[str]]) -> Response:
    https = auth.https
    cookie = auth.cookie_name
    browser = request.cookies.get(cookie)
    if request.method == "GET":
        q = dict(request.query_params)
        browser = browser or secrets.token_urlsafe(24)
        try:
            txn = auth.begin(link, q, browser)
        except LoginRefused as exc:
            return message_page(exc.message, exc.status, https=https)
        except GuestAuthError as exc:
            redirects = auth.client_redirects(link, q.get("client_id")) or []
            ru = q.get("redirect_uri") or ""
            if ru not in redirects:
                return message_page(exc.description, 400, https=https)
            params = {"error": exc.code, "error_description": exc.description}
            if q.get("state"):
                params["state"] = q["state"]
            return RedirectResponse(with_params(ru, params), 302, headers=NO_STORE)
        resp = email_page(await space_title(), txn, https=https,
                          redirect_uri=str((auth.key.unsign(txn) or {}).get("ru") or ""))
        resp.set_cookie(cookie, browser, max_age=int(TXN_TTL.total_seconds()), path="/",
                        secure=https, httponly=True, samesite="strict")
        return resp
    if request.method != "POST":
        return message_page("Method not allowed.", 405, https=https)
    if not _same_origin(request, public_url):
        return message_page("Sign-in requests must come from this page.", 403, https=https)
    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    txn = form.get("txn", "")
    ip = None
    try:
        from selfmcp_server.auth.clientip import current_client_ip

        ip = current_client_ip() or (request.client.host if request.client else None)
        if form.get("step") == "email":
            flow = await auth.send_code(link, txn, form.get("email", ""), browser, ip,
                                        space_title=await space_title(),
                                        display_name=form.get("name"))
            data = auth.key.unsign(txn) or {}
            return code_page(txn, str(flow), form.get("email", "")[:320],
                             form.get("name", "")[:40], https=https,
                             target=str(data.get("ru") or "") or None)
        if form.get("step") == "code":
            target = await auth.check_code(link, txn, form.get("flow", ""),
                                           form.get("code", ""), browser,
                                           email=form.get("email", ""),
                                           display_name=form.get("name"))
            done = RedirectResponse(target, 303, headers=NO_STORE)
            done.delete_cookie(cookie, path="/", secure=https, httponly=True,
                               samesite="strict")
            return done
    except LoginRefused as exc:
        if form.get("step") == "code" and exc.status == 400:
            data = auth.key.unsign(txn) or {}
            return code_page(txn, form.get("flow", ""), form.get("email", "")[:320],
                             form.get("name", "")[:40], https=https, note=exc.message,
                             target=str(data.get("ru") or "") or None)
        if form.get("step") == "email" and exc.status == 400:
            data = auth.key.unsign(txn) or {}
            return email_page(await space_title(), txn, https=https, note=exc.message,
                              redirect_uri=str(data.get("ru") or "") or None)
        return message_page(exc.message, exc.status, https=https)
    return message_page("Start again from your AI client.", 400, https=https)


def is_guest_token(raw: str) -> bool:
    return raw.startswith(GUEST_TOKEN_PREFIXES)
