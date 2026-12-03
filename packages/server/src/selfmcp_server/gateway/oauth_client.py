"""Upstream OAuth client: SelfMCP logs in to a connector's service (ARCH §4.6, S14, ADR 0042).

Used for remote MCPs that answer 401 + protected resource metadata and for runner
connectors that declare ``auth.oauth`` (mail: Gmail / Outlook XOAUTH2).

Flow, all of it behind ``UpstreamOAuthClient``:

1. ``begin(target, principal_id=, panel_session=)`` discovers the authorization server
   (RFC 9728 -> RFC 8414 / OIDC discovery), picks a client (owner-provided, the one of the
   existing grant, our CIMD, else DCR), stores ``state`` (hash only) bound to principal +
   panel session + instance + issuer with the PKCE verifier sealed, and returns the URL.
2. ``complete(params, principal_id=, panel_session=)`` burns the state (single use), checks
   the bindings and ``iss`` (RFC 9207), exchanges the code with PKCE and reads "connected
   as" (ID token, else userinfo). Nothing is stored yet: the result is a ``PendingLink``.
3. ``confirm(pending_id, ...)`` after the owner confirmed the account writes the access
   token into the declared token slot and the grant (refresh token, client, expiry) into
   the core-reserved output slot ``GRANT_SLOT``. ``discard`` revokes instead.
4. ``ensure_fresh(upstream_id)`` refreshes before expiry; ``invalid_grant`` raises
   ``OAuthReauthRequired`` (the instance goes back to ``auth_required``).

Tokens and client secrets are registered with the scrubber; nothing secret appears in
errors; authorization-server error text is reduced to its error code.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx2
from sqlalchemy import delete, insert, update
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.connectors import SecretSink
from selfmcp_core.contracts.secrets import SecretError, SecretNotFound, SecretResolver
from selfmcp_core.db.models import UpstreamOAuthState
from selfmcp_core.scrub import Scrubber, default_scrubber

__all__ = [
    "CALLBACK_PATH", "CLIENT_METADATA_PATH", "GRANT_SLOT", "AuthorizationStart", "LinkStatus",
    "MemoryOAuthStateStore", "OAuthClientNeeded", "OAuthDenied", "OAuthDiscoveryError",
    "OAuthIssuerMismatch", "OAuthReauthRequired", "OAuthStateError", "OAuthStateStore",
    "OAuthTarget", "OAuthTokenError", "PendingLink", "PgOAuthStateStore", "Refreshed",
    "Sealer", "ServerMetadata", "StateRow", "StaticClient", "UpstreamOAuthClient",
    "UpstreamOAuthError", "client_metadata_document", "output_slots",
]

CALLBACK_PATH = "/oauth/upstream/callback"
CLIENT_METADATA_PATH = "/oauth/client-metadata.json"
# Core-reserved output slot with the grant JSON. The ``__`` prefix can never be declared by
# a manifest (``SLOT_NAME``), so a connector can neither read nor overwrite it.
GRANT_SLOT = "__oauth_grant"

STATE_TTL = timedelta(minutes=10)
PENDING_TTL = timedelta(minutes=10)
REFRESH_SKEW = timedelta(seconds=120)
METADATA_TTL = timedelta(hours=1)
NO_EXPIRY_RECHECK = timedelta(minutes=5)  # re-read a grant whose token never expires
CLOCK_LEEWAY = timedelta(seconds=60)
MAX_BODY = 256 * 1024
MAX_PENDING = 32
HTTP_TIMEOUT_S = 10.0

# Authorization request parameters some servers need before they hand out a refresh token.
ISSUER_PARAMS: Mapping[str, Mapping[str, str]] = {
    "https://accounts.google.com": {"access_type": "offline", "prompt": "consent"},
}
_TENANT = "{tenantid}"  # multi-tenant issuer template in OIDC discovery documents
_TENANT_ID = re.compile(r"^[0-9a-fA-F-]{36}$")
_ERROR_CODE = re.compile(r"^[\x21\x23-\x5b\x5d-\x7e]{1,64}$")  # RFC 6749 §5.2 NQSCHAR
_SCOPE_TOKEN = re.compile(r"^[\x21\x23-\x5b\x5d-\x7e]{1,256}$")
# Unicode categories never shown in a label: control, format (bidi, zero-width), surrogate,
# line and paragraph separators.
_INVISIBLE = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_WWW_PARAM = re.compile(r'([a-zA-Z_]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')

AuthMethod = Literal["none", "client_secret_basic", "client_secret_post"]
HttpFactory = Callable[[], httpx2.AsyncClient]


# ------------------------------------------------------------------ errors

class UpstreamOAuthError(Exception):
    code = "oauth_error"


class OAuthDiscoveryError(UpstreamOAuthError):
    """No usable authorization server metadata, or it failed a check."""

    code = "oauth_discovery_failed"


class OAuthClientNeeded(UpstreamOAuthError):
    """The server takes neither our CIMD nor DCR: the owner has to supply a client id."""

    code = "oauth_client_needed"


class OAuthStateError(UpstreamOAuthError):
    """Unknown, reused or expired ``state``, or one started by another principal/session."""

    code = "oauth_state_invalid"


class OAuthIssuerMismatch(UpstreamOAuthError):
    """The response did not come from the server this login was started at (RFC 9207)."""

    code = "oauth_issuer_mismatch"


class OAuthDenied(UpstreamOAuthError):
    """The authorization server returned an error instead of a code."""

    code = "oauth_denied"


class OAuthTokenError(UpstreamOAuthError):
    code = "oauth_token_error"


class OAuthReauthRequired(UpstreamOAuthError):
    """No grant, no refresh token, or the refresh token was refused: log in again."""

    code = "oauth_reauth_required"


# ------------------------------------------------------------------ data

@dataclass(frozen=True)
class StaticClient:
    """A client the owner registered at the provider by hand (values come from slots)."""

    client_id: str
    client_secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class OAuthTarget:
    """What to log in to. ``authorization_server`` comes from the manifest; without it the
    server is discovered from ``resource`` (the remote MCP URL), which is then also sent
    as the RFC 8707 ``resource``."""

    upstream_id: str
    token_slot: str
    scopes: tuple[str, ...] = ()
    authorization_server: str | None = None
    resource: str | None = None
    client: StaticClient | None = None

    @classmethod
    def from_spec(cls, upstream_id: str, spec: Any, *, resource: str | None = None,
                  client: StaticClient | None = None) -> OAuthTarget:
        """From a manifest ``auth[].oauth`` block (``connectors.manifest.OAuthSpec``)."""
        if not spec.token_slot:
            raise UpstreamOAuthError("auth.oauth needs a token_slot")
        return cls(upstream_id=upstream_id, token_slot=spec.token_slot,
                   scopes=tuple(spec.scopes), authorization_server=spec.authorization_server,
                   resource=resource, client=client)


@dataclass(frozen=True)
class ServerMetadata:
    issuer: str  # the identifier this login is bound to (what was configured/advertised)
    issuer_pattern: str  # the document's own ``issuer``; may carry ``{tenantid}``
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    revocation_endpoint: str | None = None
    scopes_supported: tuple[str, ...] = ()
    pkce_methods: tuple[str, ...] | None = None
    token_auth_methods: tuple[str, ...] = ("client_secret_basic",)
    iss_parameter: bool = False
    cimd: bool = False

    def issued_by(self, iss: str, *, tenant: str | None = None) -> bool:
        if iss in (self.issuer, self.issuer_pattern) and _TENANT not in iss:
            return True
        if _TENANT not in self.issuer_pattern:
            return False
        if tenant is not None:
            return bool(_TENANT_ID.match(tenant)) and \
                iss == self.issuer_pattern.replace(_TENANT, tenant)
        head, _, tail = self.issuer_pattern.partition(_TENANT)
        mid = iss[len(head):len(iss) - len(tail)] if tail else iss[len(head):]
        return iss.startswith(head) and iss.endswith(tail) and bool(_TENANT_ID.match(mid))


@dataclass(frozen=True)
class StateRow:
    state_hash: bytes
    upstream_id: str
    principal_id: str
    panel_session_hash: bytes | None
    verifier_sealed: bytes = field(repr=False)
    issuer: str
    redirect_uri: str
    scopes: tuple[str, ...]
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None = None


@dataclass(frozen=True)
class AuthorizationStart:
    url: str  # where the owner's browser goes
    issuer: str
    expires_at: datetime


@dataclass(frozen=True)
class PendingLink:
    """Shown to the owner as "connected as <account>" before anything is stored."""

    id: str
    upstream_id: str
    issuer: str
    account: str | None  # None: the server does not say who logged in
    scopes: tuple[str, ...]
    expires_at: datetime  # of this confirmation, not of the token
    # The remote MCP itself named this authorization server and it lives on another host:
    # the panel must show the issuer host with a warning before "Confirm" (ADR 0042 §12).
    issuer_is_foreign: bool = False


@dataclass(frozen=True)
class LinkStatus:
    upstream_id: str
    issuer: str
    account: str | None
    scopes: tuple[str, ...]
    token_expires_at: datetime | None
    refreshable: bool
    linked_at: datetime | None = None
    issuer_is_foreign: bool = False


@dataclass(frozen=True)
class Refreshed:
    refreshed: bool  # True: the token slot was rewritten (re-inject file/env slots)
    token_expires_at: datetime | None


@dataclass
class _Pending:
    link: PendingLink
    principal_id: str
    panel_session: bytes | None
    access_token: str = field(repr=False)
    grant: dict[str, Any] = field(repr=False)


# ------------------------------------------------------------------ ports

class Sealer(Protocol):
    """The server-key sealing part of ``contracts.vault.VaultClient``."""

    async def seal(self, purpose: Any, aad: bytes, data: bytes) -> bytes: ...
    async def unseal(self, purpose: Any, aad: bytes, data: bytes) -> bytes: ...


class OAuthStateStore(Protocol):
    async def put(self, row: StateRow) -> None: ...
    async def take(self, state_hash: bytes, now: datetime) -> StateRow | None:
        """Mark used and return the row, only if it existed and was never used before."""
        ...
    async def purge(self, now: datetime) -> int: ...  # drop expired rows


class MemoryOAuthStateStore:
    def __init__(self) -> None:
        self.rows: dict[bytes, StateRow] = {}

    async def put(self, row: StateRow) -> None:
        self.rows[row.state_hash] = row

    async def take(self, state_hash: bytes, now: datetime) -> StateRow | None:
        row = self.rows.get(state_hash)
        if row is None or row.used_at is not None:
            return None
        self.rows[state_hash] = replace(row, used_at=now)
        return row

    async def purge(self, now: datetime) -> int:
        dead = [h for h, r in self.rows.items() if r.expires_at <= now]
        for h in dead:
            del self.rows[h]
        return len(dead)


class PgOAuthStateStore:
    """Table ``upstream_oauth_state`` (migration 0005)."""

    def __init__(self, engine: Callable[[], AsyncEngine]) -> None:
        self._engine = engine

    async def put(self, row: StateRow) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(insert(UpstreamOAuthState).values(
                state_hash=row.state_hash, upstream_id=row.upstream_id,
                principal_id=row.principal_id, panel_session_hash=row.panel_session_hash,
                verifier_sealed=row.verifier_sealed, issuer=row.issuer,
                redirect_uri=row.redirect_uri, scopes=list(row.scopes),
                created_at=row.created_at, expires_at=row.expires_at))

    async def take(self, state_hash: bytes, now: datetime) -> StateRow | None:
        t = UpstreamOAuthState
        stmt = (update(t).where(t.state_hash == state_hash, t.used_at.is_(None))
                .values(used_at=now)
                .returning(t.upstream_id, t.principal_id, t.panel_session_hash,
                           t.verifier_sealed, t.issuer, t.redirect_uri, t.scopes,
                           t.created_at, t.expires_at))
        async with self._engine().begin() as conn:
            r = (await conn.execute(stmt)).first()
        if r is None:
            return None
        return StateRow(
            state_hash=state_hash, upstream_id=r.upstream_id, principal_id=r.principal_id,
            panel_session_hash=(bytes(r.panel_session_hash)
                                if r.panel_session_hash is not None else None),
            verifier_sealed=bytes(r.verifier_sealed), issuer=r.issuer,
            redirect_uri=r.redirect_uri, scopes=tuple(r.scopes or ()),
            created_at=r.created_at, expires_at=r.expires_at)

    async def purge(self, now: datetime) -> int:
        t = UpstreamOAuthState
        async with self._engine().begin() as conn:
            res = await conn.execute(delete(t).where(t.expires_at <= now))
        return int(getattr(res, "rowcount", 0) or 0)


# ------------------------------------------------------------------ pure helpers

def output_slots(token_slot: str) -> tuple[str, str]:
    """The output slots an OAuth instance needs declared in the vault (``declare_slots``)."""
    return (token_slot, GRANT_SLOT)


def client_metadata_document(public_url: str, *, client_name: str = "SelfMCP") -> dict[str, Any]:
    """Our Client ID Metadata Document, served at ``CLIENT_METADATA_PATH``."""
    base = public_url.rstrip("/")
    return {
        "client_id": base + CLIENT_METADATA_PATH,
        "client_name": client_name,
        "redirect_uris": [base + CALLBACK_PATH],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _challenge(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def _state_hash(state: str) -> bytes:
    return hashlib.sha256(state.encode("utf-8")).digest()


def _nonce(state: str) -> str:
    """OIDC nonce derived from the state: nothing extra to store, same single use."""
    return _b64url(hashlib.sha256(b"selfmcp-oidc-nonce\0" + state.encode("utf-8")).digest())


def _aad(state_hash: bytes, upstream_id: str) -> bytes:
    return state_hash + b"\0" + upstream_id.encode("utf-8")


def _check_url(url: str, what: str) -> str:
    """https, no credentials/fragment, public host. The transport re-checks what the name
    resolves to (``connectors.remote_net.PinnedTransport``)."""
    from selfmcp_server.connectors.remote_net import RemoteHostDenied, check_remote_url

    try:
        check_remote_url(url)
    except RemoteHostDenied as exc:
        raise OAuthDiscoveryError(f"{what} is not an allowed https URL") from exc
    return url


def _same_resource(a: str, b: str) -> bool:
    def norm(u: str) -> tuple[str, str, str, str]:
        s = urlsplit(u)
        return (s.scheme.lower(), s.netloc.lower(), s.path.rstrip("/"), s.query)
    return norm(a) == norm(b)


def _origin(url: str) -> tuple[str, int]:
    s = urlsplit(url)
    return ((s.hostname or "").lower().rstrip("."), s.port or 443)


def _issuer_matches(expected: str, got: str) -> bool:
    """RFC 8414 §3.3: the document's ``issuer`` equals the one asked for. One relaxation:
    a multi-tenant document may answer with a ``{tenantid}`` path segment."""
    if got == expected:
        return True
    if _TENANT not in got:
        return False
    e, g = urlsplit(expected), urlsplit(got)
    ep, gp = e.path.split("/"), g.path.split("/")
    return ((e.scheme, e.netloc, e.query) == (g.scheme, g.netloc, g.query)
            and len(ep) == len(gp)
            and all(x == y or y == _TENANT for x, y in zip(ep, gp, strict=True)))


def _metadata_urls(issuer: str) -> list[str]:
    s = urlsplit(issuer)
    origin, path = f"{s.scheme}://{s.netloc}", s.path.rstrip("/")
    if not path:
        return [origin + "/.well-known/oauth-authorization-server",
                origin + "/.well-known/openid-configuration"]
    return [origin + "/.well-known/oauth-authorization-server" + path,
            origin + "/.well-known/openid-configuration" + path,
            origin + path + "/.well-known/openid-configuration"]


def _resource_metadata_urls(resource: str) -> list[str]:
    s = urlsplit(resource)
    origin, path = f"{s.scheme}://{s.netloc}", s.path.rstrip("/")
    urls = [origin + "/.well-known/oauth-protected-resource" + path] if path else []
    return [*urls, origin + "/.well-known/oauth-protected-resource"]


def _www_params(header: str | None) -> dict[str, str]:
    if not header or not header.strip().lower().startswith("bearer"):
        return {}
    out: dict[str, str] = {}
    for m in _WWW_PARAM.finditer(header[6:]):
        value = m.group(2) if m.group(2) is not None else m.group(3)
        out.setdefault(m.group(1).lower(), re.sub(r"\\(.)", r"\1", value))
    return out


def _str_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(v for v in value if isinstance(v, str))


def _scopes(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = value.split()
    return tuple(dict.fromkeys(s for s in _str_list(value) if _SCOPE_TOKEN.match(s)))


def _label(value: Any) -> str | None:
    """An account name for the panel: one line, no control, bidi, zero-width or other
    invisible format characters (ADR 0004: nothing that helps to imitate another name)."""
    if not isinstance(value, str):
        return None
    text = "".join(c for c in value if unicodedata.category(c) not in _INVISIBLE)
    text = text.strip()[:200]
    return text or None


def _error_code(body: Any) -> str:
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and _ERROR_CODE.match(code) else "error"


def _parse_metadata(issuer: str, doc: Any, *, strict_pkce: bool) -> ServerMetadata:
    if not isinstance(doc, dict):
        raise OAuthDiscoveryError("authorization server metadata is not an object")
    got = doc.get("issuer")
    if not isinstance(got, str) or not _issuer_matches(issuer, got):
        raise OAuthIssuerMismatch("authorization server metadata names another issuer")
    auth_ep, token_ep = doc.get("authorization_endpoint"), doc.get("token_endpoint")
    if not isinstance(auth_ep, str) or not isinstance(token_ep, str):
        raise OAuthDiscoveryError("authorization server metadata lacks endpoints")
    raw_pkce = doc.get("code_challenge_methods_supported")
    pkce = _str_list(raw_pkce) if raw_pkce is not None else None
    if (pkce is not None and "S256" not in pkce) or (pkce is None and strict_pkce):
        raise OAuthDiscoveryError("authorization server does not offer PKCE S256")
    if "code" not in _str_list(doc.get("response_types_supported") or ["code"]):
        raise OAuthDiscoveryError("authorization server does not offer the code flow")

    def optional(key: str) -> str | None:
        v = doc.get(key)
        return _check_url(v, key) if isinstance(v, str) and v else None

    return ServerMetadata(
        issuer=issuer, issuer_pattern=got,
        authorization_endpoint=_check_url(auth_ep, "authorization_endpoint"),
        token_endpoint=_check_url(token_ep, "token_endpoint"),
        registration_endpoint=optional("registration_endpoint"),
        userinfo_endpoint=optional("userinfo_endpoint"),
        revocation_endpoint=optional("revocation_endpoint"),
        scopes_supported=_scopes(doc.get("scopes_supported")),
        pkce_methods=pkce,
        token_auth_methods=(_str_list(doc.get("token_endpoint_auth_methods_supported"))
                            or ("client_secret_basic",)),
        iss_parameter=doc.get("authorization_response_iss_parameter_supported") is True,
        cimd=doc.get("client_id_metadata_document_supported") is True)


def _secret_method(meta: ServerMetadata) -> AuthMethod:
    if "client_secret_basic" in meta.token_auth_methods:
        return "client_secret_basic"
    if "client_secret_post" in meta.token_auth_methods:
        return "client_secret_post"
    raise OAuthDiscoveryError("authorization server offers no supported client authentication")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# ------------------------------------------------------------------ the client

class UpstreamOAuthClient:
    def __init__(self, *, store: OAuthStateStore, sealer: Sealer, sink: SecretSink,
                 resolver: SecretResolver, public_url: str, http: HttpFactory | None = None,
                 clock: Clock = system_clock, scrubber: Scrubber | None = None,
                 client_name: str = "SelfMCP", offer_cimd: bool = True) -> None:
        self._store = store
        self._sealer = sealer
        self._sink = sink
        self._resolver = resolver
        self._base = public_url.rstrip("/")
        self._http = http or _pinned_http
        self._clock = clock
        self._scrubber = scrubber if scrubber is not None else default_scrubber
        self._client_name = client_name
        self._offer_cimd = offer_cimd
        self._metadata: dict[tuple[str, bool], tuple[ServerMetadata, datetime]] = {}
        self._pending: dict[str, _Pending] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._expiry: dict[str, datetime | None] = {}
        self._checked: dict[str, datetime] = {}  # last grant read, for tokens without expiry
        self._stale: set[str] = set()  # the token slot is behind the grant: refresh again
        self._orphans: list[_Pending] = []  # unconfirmed logins waiting to be revoked

    @property
    def redirect_uri(self) -> str:
        return self._base + CALLBACK_PATH

    def client_metadata(self) -> dict[str, Any]:
        return client_metadata_document(self._base, client_name=self._client_name)

    # ---- HTTP (bounded, no redirects, never raises transport errors past this class)
    async def _request(self, method: str, url: str, *, what: str,
                       headers: Mapping[str, str] | None = None,
                       data: Mapping[str, str] | None = None,
                       json_body: Any = None) -> tuple[int, httpx2.Headers, Any]:
        _check_url(url, what)
        hdrs = {"Accept": "application/json", **(headers or {})}
        try:
            async with self._http() as client, client.stream(
                    method, url, headers=hdrs, data=data, json=json_body,
                    follow_redirects=False) as resp:
                raw = b""
                async for chunk in resp.aiter_bytes():
                    raw += chunk
                    if len(raw) > MAX_BODY:
                        raise OAuthDiscoveryError(f"{what}: response too large")
                status, resp_headers = resp.status_code, resp.headers
        except UpstreamOAuthError:
            raise
        except Exception as exc:  # transport, TLS, timeout, SSRF guard
            raise OAuthDiscoveryError(f"{what}: request failed ({type(exc).__name__})") from None
        try:
            body: Any = json.loads(raw) if raw else None
        except ValueError:
            body = None
        return status, resp_headers, body

    # ---- discovery
    async def discover_issuer(self, issuer: str, *, strict_pkce: bool = False) -> ServerMetadata:
        """RFC 8414 / OIDC discovery for ``issuer``; the document must name that issuer."""
        key, now = (issuer, strict_pkce), self._clock.now()
        hit = self._metadata.get(key)
        if hit is not None and now - hit[1] < METADATA_TTL:
            return hit[0]
        _check_url(issuer, "authorization server")
        if urlsplit(issuer).query:
            raise OAuthDiscoveryError("authorization server issuer must not carry a query")
        for url in _metadata_urls(issuer):
            status, _, doc = await self._request("GET", url, what="authorization server metadata")
            if status == 200 and isinstance(doc, dict):
                meta = _parse_metadata(issuer, doc, strict_pkce=strict_pkce)
                self._metadata[key] = (meta, now)
                return meta
        raise OAuthDiscoveryError("authorization server metadata not found")

    async def discover_resource(self, resource: str, *, www_authenticate: str | None = None
                                ) -> tuple[ServerMetadata, tuple[str, ...]]:
        """RFC 9728: protected resource metadata of a remote MCP -> its authorization
        server. Returns the metadata and the scopes the resource asks for."""
        _check_url(resource, "remote url")
        if www_authenticate is None:
            status, headers, _ = await self._request(
                "GET", resource, what="remote", headers={
                    "Accept": "application/json, text/event-stream"})
            www_authenticate = headers.get("www-authenticate") if status == 401 else None
        hint = _www_params(www_authenticate)
        urls = [hint["resource_metadata"]] if hint.get("resource_metadata") else []
        urls += [u for u in _resource_metadata_urls(resource) if u not in urls]
        for url in urls:
            status, _, doc = await self._request("GET", url, what="resource metadata")
            if status != 200 or not isinstance(doc, dict):
                continue
            named = doc.get("resource")
            if not isinstance(named, str) or not _same_resource(named, resource):
                raise OAuthDiscoveryError("resource metadata describes another resource")
            servers = _str_list(doc.get("authorization_servers"))
            if not servers:
                raise OAuthDiscoveryError("resource metadata names no authorization server")
            meta = await self.discover_issuer(servers[0], strict_pkce=True)
            return meta, _scopes(hint.get("scope")) or _scopes(doc.get("scopes_supported"))
        raise OAuthDiscoveryError("remote does not publish protected resource metadata")

    # ---- client identity
    async def _register(self, meta: ServerMetadata, scopes: Sequence[str]) -> dict[str, Any]:
        assert meta.registration_endpoint is not None
        doc = self.client_metadata()
        doc.pop("client_id")
        if scopes:
            doc["scope"] = " ".join(scopes)
        status, _, body = await self._request("POST", meta.registration_endpoint,
                                              what="client registration", json_body=doc)
        if status not in (200, 201) or not isinstance(body, dict) \
                or not isinstance(body.get("client_id"), str):
            raise OAuthClientNeeded("the service refused to register SelfMCP as a client")
        secret = body.get("client_secret")
        secret = secret if isinstance(secret, str) and secret else None
        if secret:
            self._scrubber.add_secret(secret)
        method: AuthMethod = "none"
        if secret:
            asked = body.get("token_endpoint_auth_method")
            method = asked if asked in ("client_secret_basic", "client_secret_post") \
                else _secret_method(meta)
        return {"client_id": body["client_id"], "client_secret": secret,
                "auth_method": method, "client_source": "dcr"}

    async def _pick_client(self, target: OAuthTarget, meta: ServerMetadata,
                           scopes: Sequence[str]) -> dict[str, Any]:
        if target.client is not None:
            secret = target.client.client_secret or None
            if secret:
                self._scrubber.add_secret(secret)
            return {"client_id": target.client.client_id, "client_secret": secret,
                    "auth_method": _secret_method(meta) if secret else "none",
                    "client_source": "owner"}
        if self._offer_cimd and meta.cimd and self._base.startswith("https://"):
            return {"client_id": self._base + CLIENT_METADATA_PATH, "client_secret": None,
                    "auth_method": "none", "client_source": "cimd"}
        old = await self._grant(target.upstream_id)
        if old and old.get("issuer") == meta.issuer and old.get("client_source") == "dcr" \
                and isinstance(old.get("client_id"), str) \
                and old.get("redirect_uri") == self.redirect_uri:
            return {k: old.get(k) for k in ("client_id", "client_secret", "auth_method",
                                            "client_source")}
        if meta.registration_endpoint:
            return await self._register(meta, scopes)
        raise OAuthClientNeeded(
            "this service needs a client id registered by the owner (no CIMD, no DCR)")

    # ---- step 1
    async def begin(self, target: OAuthTarget, *, principal_id: str,
                    panel_session: bytes | None,
                    www_authenticate: str | None = None) -> AuthorizationStart:
        """Start a login. ``panel_session`` is ``PanelSession.id_hash`` of the session that
        pressed "Connect"; None only for the CLI path."""
        if not target.token_slot or target.token_slot == GRANT_SLOT:
            raise UpstreamOAuthError("auth.oauth needs a token_slot")
        now = self._clock.now()
        await self._store.purge(now)
        wanted = _scopes(list(target.scopes))
        # Strict PKCE and the "foreign issuer" warning apply to a server the remote named
        # itself; both are decided here once and travel in the sealed context.
        discovered = False
        if target.authorization_server:
            meta = await self.discover_issuer(target.authorization_server)
        elif target.resource:
            meta, hinted = await self.discover_resource(
                target.resource, www_authenticate=www_authenticate)
            wanted = wanted or hinted
            discovered = True
        else:
            raise UpstreamOAuthError("nothing to log in to: no authorization server or url")
        if target.resource:
            _check_url(target.resource, "remote url")
        # "connected as" needs an identity: ask for it wherever the server is OIDC.
        scopes = list(wanted)
        if "openid" in meta.scopes_supported:
            scopes += [s for s in ("openid", "email")
                       if s in meta.scopes_supported and s not in scopes]
        client = await self._pick_client(target, meta, scopes)

        # State, verifier and code are single use and worthless once burned: they are not
        # registered with the scrubber, whose set only grows (ADR 0042 §13).
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        state_hash = _state_hash(state)
        foreign = discovered and _origin(meta.issuer) != _origin(str(target.resource))
        blob = json.dumps({"v": 1, "verifier": verifier, "token_slot": target.token_slot,
                           "resource": target.resource, "strict_pkce": discovered,
                           "issuer_foreign": foreign, **client}).encode("utf-8")
        sealed = await self._sealer.seal("oauth_state", _aad(state_hash, target.upstream_id),
                                         blob)
        expires = now + STATE_TTL
        await self._store.put(StateRow(
            state_hash=state_hash, upstream_id=target.upstream_id, principal_id=principal_id,
            panel_session_hash=panel_session, verifier_sealed=sealed, issuer=meta.issuer,
            redirect_uri=self.redirect_uri, scopes=tuple(scopes), created_at=now,
            expires_at=expires))

        params = {"response_type": "code", "client_id": client["client_id"],
                  "redirect_uri": self.redirect_uri, "state": state,
                  "code_challenge": _challenge(verifier), "code_challenge_method": "S256"}
        if scopes:
            params["scope"] = " ".join(scopes)
        if "openid" in scopes:
            params["nonce"] = _nonce(state)
        if target.resource:
            params["resource"] = target.resource
        params |= {k: v for k, v in ISSUER_PARAMS.get(meta.issuer, {}).items()
                   if k not in params}
        ep = urlsplit(meta.authorization_endpoint)
        # the endpoint's own query is kept, minus anything that would duplicate ours
        own = [(k, v) for k, v in parse_qsl(ep.query, keep_blank_values=True)
               if k not in params]
        query = urlencode([*own, *params.items()])
        return AuthorizationStart(url=urlunsplit(ep._replace(query=query)),
                                  issuer=meta.issuer, expires_at=expires)

    # ---- step 2
    async def complete(self, params: Mapping[str, str], *, principal_id: str,
                       panel_session: bytes | None) -> PendingLink:
        """Handle the redirect back (query of ``CALLBACK_PATH``). The state is burned by
        the first attempt, whatever its outcome."""
        state = params.get("state")
        if not state or len(state) > 512:
            raise OAuthStateError("this login link is not valid")
        now = self._clock.now()
        state_hash = _state_hash(state)
        row = await self._store.take(state_hash, now)
        if row is None:
            raise OAuthStateError("this login was already used or never started here")
        if now >= row.expires_at:
            raise OAuthStateError("this login expired; start again")
        if not hmac.compare_digest(row.principal_id.encode(), principal_id.encode()):
            raise OAuthStateError("this login was started by someone else")
        if not hmac.compare_digest(row.panel_session_hash or b"", panel_session or b"") \
                or (row.panel_session_hash is None) != (panel_session is None):
            raise OAuthStateError("this login was started in another browser session")
        try:
            ctx = json.loads(await self._sealer.unseal(
                "oauth_state", _aad(state_hash, row.upstream_id), row.verifier_sealed))
        except Exception as exc:
            raise OAuthStateError("this login cannot be read; start again") from exc

        meta = await self.discover_issuer(row.issuer,
                                          strict_pkce=ctx.get("strict_pkce") is True)
        iss = params.get("iss")
        if iss is not None:
            if not meta.issued_by(iss):
                raise OAuthIssuerMismatch("the answer came from another authorization server")
        elif meta.iss_parameter:
            raise OAuthIssuerMismatch("the authorization server did not identify itself")
        if params.get("error"):
            raise OAuthDenied(f"the service refused the login ({_error_code(dict(params))})")
        code = params.get("code")
        if not code:
            raise OAuthStateError("the service returned no authorization code")

        form = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": row.redirect_uri, "code_verifier": ctx["verifier"]}
        tokens = await self._token_request(meta.token_endpoint, form, ctx)
        granted = _scopes(tokens.get("scope")) or row.scopes
        account = await self._account(meta, tokens, ctx, state, now, granted)
        expires_at = self._expires_at(tokens, now)
        refresh = tokens.get("refresh_token")
        grant = {
            "v": 1, "issuer": meta.issuer, "token_endpoint": meta.token_endpoint,
            "revocation_endpoint": meta.revocation_endpoint, "redirect_uri": row.redirect_uri,
            "client_id": ctx["client_id"], "client_secret": ctx.get("client_secret"),
            "auth_method": ctx.get("auth_method", "none"),
            "client_source": ctx.get("client_source"), "token_slot": ctx["token_slot"],
            "resource": ctx.get("resource"), "scopes": list(granted),
            "refresh_token": refresh if isinstance(refresh, str) and refresh else None,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "account": account, "linked_at": now.isoformat(),
            "issuer_foreign": ctx.get("issuer_foreign") is True,
        }
        link = PendingLink(id=secrets.token_urlsafe(24), upstream_id=row.upstream_id,
                           issuer=meta.issuer, account=account, scopes=granted,
                           expires_at=now + PENDING_TTL,
                           issuer_is_foreign=grant["issuer_foreign"])
        self._drop_stale_pending(now)
        # one pending confirmation per instance: a newer login replaces the older one
        for pid in [p for p, v in self._pending.items()
                    if v.link.upstream_id == row.upstream_id]:
            self._orphans.append(self._pending.pop(pid))
        self._pending[link.id] = _Pending(link, principal_id, panel_session,
                                          tokens["access_token"], grant)
        await self._revoke_orphans(grant)
        return link

    # ---- step 3
    def _take_pending(self, pending_id: str, principal_id: str,
                      panel_session: bytes | None) -> _Pending:
        self._drop_stale_pending(self._clock.now())
        p = self._pending.get(pending_id)
        if p is None or p.principal_id != principal_id \
                or not hmac.compare_digest(p.panel_session or b"", panel_session or b"") \
                or (p.panel_session is None) != (panel_session is None):
            raise OAuthStateError("this confirmation expired; connect again")
        del self._pending[pending_id]
        return p

    async def confirm(self, pending_id: str, *, principal_id: str,
                      panel_session: bytes | None) -> LinkStatus:
        """The owner confirmed "connected as": store the grant, then the access token."""
        p = self._take_pending(pending_id, principal_id, panel_session)
        up = p.link.upstream_id
        await self._sink.write_output(up, GRANT_SLOT, json.dumps(p.grant))
        await self._sink.write_output(up, p.grant["token_slot"], p.access_token)
        self._expiry[up] = _parse_time(p.grant.get("expires_at"))
        self._checked[up] = self._clock.now()
        self._stale.discard(up)
        await self._revoke_orphans(p.grant)
        return self._status(up, p.grant)

    async def discard(self, pending_id: str, *, principal_id: str,
                      panel_session: bytes | None) -> None:
        """The owner said "not me": nothing is stored, the tokens are revoked (best effort)."""
        p = self._take_pending(pending_id, principal_id, panel_session)
        await self._revoke(p.grant, p.grant.get("refresh_token") or p.access_token)
        await self._revoke_orphans()

    def _drop_stale_pending(self, now: datetime) -> None:
        for pid in [p for p, v in self._pending.items() if v.link.expires_at <= now]:
            self._orphans.append(self._pending.pop(pid))
        while len(self._pending) >= MAX_PENDING:
            self._orphans.append(self._pending.pop(next(iter(self._pending))))

    async def _revoke_orphans(self, successor: Mapping[str, Any] | None = None) -> None:
        """Revoke the tokens of logins nobody confirmed (replaced, expired, evicted); best
        effort. Skipped when a login the hub keeps (``successor`` or the stored grant) is
        for the same account and client: some services revoke the whole consent, not one
        token, and that would kill the live link."""
        orphans, self._orphans = self._orphans, []
        for p in orphans:
            g = p.grant
            kept: list[Mapping[str, Any] | None] = [successor]
            with contextlib.suppress(Exception):  # vault locked or away: compare what we have
                kept.append(await self._grant(p.link.upstream_id))
            if g.get("account") and any(
                    k is not None and all(k.get(f) == g.get(f)
                                          for f in ("issuer", "client_id", "account"))
                    for k in kept):
                continue
            await self._revoke(g, g.get("refresh_token") or p.access_token)

    # ---- refresh, status, revoke
    async def ensure_fresh(self, upstream_id: str, *, force: bool = False) -> Refreshed:
        """Refresh the access token when it is about to expire. Call before a runner start
        and before a remote call; cheap while the cached expiry is far away."""
        now = self._clock.now()
        if not force and upstream_id not in self._stale and upstream_id in self._expiry:
            known = self._expiry[upstream_id]
            if known is not None and known - now > REFRESH_SKEW:
                return Refreshed(False, known)
            # A token without expiry: do not ask the vault on every call (each resolve is
            # audited and rate limited); a 401 from the service is answered with force.
            checked = self._checked.get(upstream_id)
            if known is None and checked is not None and now - checked < NO_EXPIRY_RECHECK:
                return Refreshed(False, None)
        lock = self._locks.setdefault(upstream_id, asyncio.Lock())
        async with lock:
            force = force or upstream_id in self._stale
            grant = await self._grant(upstream_id)
            if grant is None:
                raise OAuthReauthRequired("not connected yet")
            expires_at = _parse_time(grant.get("expires_at"))
            self._expiry[upstream_id] = expires_at
            self._checked[upstream_id] = now
            if not force and (expires_at is None or expires_at - now > REFRESH_SKEW):
                return Refreshed(False, expires_at)
            refresh = grant.get("refresh_token")
            if not refresh:
                if expires_at is not None and expires_at > now and not force:
                    return Refreshed(False, expires_at)  # still valid, just not renewable
                raise OAuthReauthRequired("the login expired and cannot be renewed")
            form = {"grant_type": "refresh_token", "refresh_token": refresh}
            try:
                tokens = await self._token_request(str(grant["token_endpoint"]), form, grant)
            except OAuthTokenError as exc:
                if getattr(exc, "oauth_error", "") in ("invalid_grant", "invalid_client",
                                                      "unauthorized_client"):
                    self._expiry.pop(upstream_id, None)
                    raise OAuthReauthRequired("the service asks to log in again") from None
                raise
            new_expiry = self._expires_at(tokens, now)
            rotated = tokens.get("refresh_token")
            grant = {**grant, "expires_at": new_expiry.isoformat() if new_expiry else None,
                     "refresh_token": rotated if isinstance(rotated, str) and rotated
                     else refresh}
            if scope := _scopes(tokens.get("scope")):
                grant["scopes"] = list(scope)
            # grant first: a rotated refresh token must not be lost if the second write fails
            await self._sink.write_output(upstream_id, GRANT_SLOT, json.dumps(grant))
            try:
                await self._sink.write_output(upstream_id, str(grant["token_slot"]),
                                              tokens["access_token"])
            except BaseException:
                # the grant says "fresh" while the slot holds the old token: refresh again
                self._expiry.pop(upstream_id, None)
                self._stale.add(upstream_id)
                raise
            self._stale.discard(upstream_id)
            self._expiry[upstream_id] = new_expiry
            return Refreshed(True, new_expiry)

    async def status(self, upstream_id: str) -> LinkStatus | None:
        grant = await self._grant(upstream_id)
        return self._status(upstream_id, grant) if grant else None

    async def revoke(self, upstream_id: str) -> bool:
        """Before an instance is removed or disconnected: revoke at the service (RFC 7009,
        best effort). Vault items are trashed by the caller's ``SecretSink.unbind``."""
        self._expiry.pop(upstream_id, None)
        self._checked.pop(upstream_id, None)
        grant = await self._grant(upstream_id)
        if not grant or not grant.get("refresh_token"):
            return False
        return await self._revoke(grant, str(grant["refresh_token"]))

    def forget(self, upstream_id: str) -> None:
        """Drop cached state of an instance (after remove, or after an external rewrite)."""
        self._expiry.pop(upstream_id, None)
        self._checked.pop(upstream_id, None)
        self._stale.discard(upstream_id)
        lock = self._locks.get(upstream_id)
        if lock is not None and not lock.locked():  # a running refresh keeps its lock
            del self._locks[upstream_id]
        # unconfirmed logins of the instance are revoked by the next login/confirm/discard
        for pid in [p for p, v in self._pending.items() if v.link.upstream_id == upstream_id]:
            self._orphans.append(self._pending.pop(pid))

    # ---- internals
    async def _grant(self, upstream_id: str) -> dict[str, Any] | None:
        try:
            raw = await self._resolver.resolve(GRANT_SLOT, upstream_id=upstream_id,
                                               slot=GRANT_SLOT)
        except SecretNotFound:
            return None
        except SecretError as exc:
            if exc.code == "secret_not_allowed":  # slot not declared: never linked
                return None
            raise
        try:
            grant = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(grant, dict) or grant.get("v") != 1:
            return None
        for key in ("refresh_token", "client_secret"):
            if isinstance(grant.get(key), str):
                self._scrubber.add_secret(grant[key])
        return grant

    def _status(self, upstream_id: str, grant: Mapping[str, Any]) -> LinkStatus:
        return LinkStatus(
            upstream_id=upstream_id, issuer=str(grant.get("issuer", "")),
            account=_label(grant.get("account")), scopes=_scopes(grant.get("scopes")),
            token_expires_at=_parse_time(grant.get("expires_at")),
            refreshable=bool(grant.get("refresh_token")),
            linked_at=_parse_time(grant.get("linked_at")),
            issuer_is_foreign=grant.get("issuer_foreign") is True)

    @staticmethod
    def _expires_at(tokens: Mapping[str, Any], now: datetime) -> datetime | None:
        raw = tokens.get("expires_in")
        try:
            seconds = int(raw) if raw is not None and not isinstance(raw, bool) else None
        except (TypeError, ValueError):
            seconds = None
        return now + timedelta(seconds=seconds) if seconds and seconds > 0 else None

    def _client_auth(self, form: dict[str, str], who: Mapping[str, Any]) -> dict[str, str]:
        client_id, secret = str(who["client_id"]), who.get("client_secret")
        method = who.get("auth_method") or "none"
        if secret and method == "client_secret_basic":
            pair = f"{quote(client_id, safe='')}:{quote(str(secret), safe='')}"
            return {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()}
        form["client_id"] = client_id
        if secret:
            form["client_secret"] = str(secret)
        return {}

    async def _token_request(self, endpoint: str, form: dict[str, str],
                             who: Mapping[str, Any]) -> dict[str, Any]:
        """POST to the token endpoint. ``who`` carries client id/secret/method/resource."""
        form = dict(form)
        if who.get("resource"):
            form["resource"] = str(who["resource"])
        headers = self._client_auth(form, who)
        try:
            status, _, body = await self._request("POST", endpoint, what="token endpoint",
                                                  headers=headers, data=form)
        except OAuthDiscoveryError as exc:
            raise OAuthTokenError(str(exc)) from None
        if status != 200 or not isinstance(body, dict) or "error" in body:
            err = OAuthTokenError(
                f"the service refused to issue a token ({_error_code(body)}, HTTP {status})")
            err.oauth_error = _error_code(body)  # type: ignore[attr-defined]
            raise err
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise OAuthTokenError("the service returned no access token")
        if str(body.get("token_type", "")).lower() != "bearer":
            raise OAuthTokenError("the service returned an unsupported token type")
        for key in ("access_token", "refresh_token", "id_token"):
            if isinstance(body.get(key), str):
                self._scrubber.add_secret(body[key])
        return body

    async def _account(self, meta: ServerMetadata, tokens: Mapping[str, Any],
                       ctx: Mapping[str, Any], state: str, now: datetime,
                       granted: Sequence[str]) -> str | None:
        """"Connected as": ID token claims, else the userinfo endpoint, else unknown."""
        claims: dict[str, Any] | None = None
        id_token = tokens.get("id_token")
        if isinstance(id_token, str) and id_token:
            claims = self._id_claims(meta, id_token, str(ctx["client_id"]), state, now)
            if label := self._claims_label(claims):
                return label
        if meta.userinfo_endpoint and "openid" in granted:
            try:
                status, _, info = await self._request(
                    "GET", meta.userinfo_endpoint, what="userinfo",
                    headers={"Authorization": f"Bearer {tokens['access_token']}"})
            except OAuthDiscoveryError:
                return None
            if status == 200 and isinstance(info, dict) and isinstance(info.get("sub"), str):
                if claims is not None and claims.get("sub") != info["sub"]:
                    raise OAuthTokenError("the service described two different accounts")
                return self._claims_label(info)
        return None

    @staticmethod
    def _claims_label(claims: Mapping[str, Any]) -> str | None:
        if claims.get("email_verified") is not False and (lbl := _label(claims.get("email"))):
            return lbl
        for key in ("preferred_username", "name", "sub"):
            if lbl := _label(claims.get(key)):
                return lbl
        return None

    @staticmethod
    def _id_claims(meta: ServerMetadata, id_token: str, client_id: str, state: str,
                   now: datetime) -> dict[str, Any]:
        """Claims of an ID token received straight from the token endpoint over TLS (OIDC
        Core §3.1.3.7 allows skipping the signature there); iss, aud, exp and nonce are
        checked."""
        try:
            payload = id_token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (IndexError, ValueError):
            raise OAuthTokenError("the service returned an unreadable ID token") from None
        if not isinstance(claims, dict):
            raise OAuthTokenError("the service returned an unreadable ID token")
        tenant = claims.get("tid") if isinstance(claims.get("tid"), str) else None
        iss = claims.get("iss")
        if not isinstance(iss, str) or not meta.issued_by(iss, tenant=tenant):
            raise OAuthIssuerMismatch("the ID token was issued by another server")
        aud = claims.get("aud")
        if client_id not in (aud if isinstance(aud, list) else [aud]):
            raise OAuthTokenError("the ID token was issued to another client")
        exp = claims.get("exp")
        if not isinstance(exp, int | float) or isinstance(exp, bool) \
                or exp < (now - CLOCK_LEEWAY).timestamp():
            raise OAuthTokenError("the ID token expired")
        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce, _nonce(state)):
            raise OAuthTokenError("the ID token belongs to another login")
        return claims

    async def _revoke(self, grant: Mapping[str, Any], token: str) -> bool:
        endpoint = grant.get("revocation_endpoint")
        if not isinstance(endpoint, str) or not endpoint or not token:
            return False
        form = {"token": token}
        try:
            headers = self._client_auth(form, grant)
            status, _, _ = await self._request("POST", endpoint, what="revocation",
                                               headers=headers, data=form)
        except UpstreamOAuthError:
            return False
        return status == 200


def _pinned_http() -> httpx2.AsyncClient:
    """Production HTTP: resolve once, refuse internal addresses, no proxies from the env."""
    from selfmcp_server.connectors.remote_net import PinnedTransport

    return httpx2.AsyncClient(transport=PinnedTransport(), timeout=HTTP_TIMEOUT_S,
                              follow_redirects=False, trust_env=False)
