"""Upstream OAuth client (WS-UpOAuth, ARCH §4.6, S14): a fake authorization server behind a
mock transport, the fake vault as sealer + secret store. No network, no real accounts.
Secret-shaped values are generated at runtime."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx2
import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.connectors.manifest import parse_manifest
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.m3_fakes import FakeVault
from selfmcp_core.vault_secrets import VaultSecrets
from selfmcp_server.gateway import oauth_client as oc
from selfmcp_server.gateway.oauth_client import (
    GRANT_SLOT,
    MemoryOAuthStateStore,
    OAuthClientNeeded,
    OAuthDenied,
    OAuthDiscoveryError,
    OAuthIssuerMismatch,
    OAuthReauthRequired,
    OAuthStateError,
    OAuthTarget,
    OAuthTokenError,
    PgOAuthStateStore,
    StateRow,
    StaticClient,
    UpstreamOAuthClient,
    client_metadata_document,
    output_slots,
)

pytestmark = pytest.mark.m3

REPO = Path(__file__).resolve().parents[4]
BASE = "https://hub.example"
ISSUER = "https://as.example"
MCP = "https://mcp.example/mcp"
UP = "up_demo"
OWNER = "owner"
SESSION = hashlib.sha256(b"panel cookie").digest()


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakeAS:
    """One authorization server + one protected MCP resource + a browser that logs in."""

    def __init__(self, issuer: str = ISSUER, *, oidc: bool = True) -> None:
        self.issuer = issuer
        self.oidc = oidc
        self.account = "owner@mail.example"
        self.meta: dict[str, Any] = {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token",
            "revocation_endpoint": issuer + "/revoke",
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
            "response_types_supported": ["code"],
        }
        if oidc:
            self.meta |= {"scopes_supported": ["openid", "email", "mail"],
                          "userinfo_endpoint": issuer + "/userinfo"}
        self.metadata_path = "/.well-known/oauth-authorization-server"
        self.prm: dict[str, Any] | None = {"resource": MCP, "authorization_servers": [issuer]}
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh_tokens: dict[str, str] = {}  # token -> client_id
        self.access_tokens: set[str] = set()
        self.clients: dict[str, str | None] = {}
        self.revoked: list[str] = []
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.token_error: str | None = None
        self.expires_in: int | None = 3600
        self.issue_refresh = True
        self.id_token_patch: dict[str, Any] = {}
        self.send_id_token = oidc
        self.registrations = 0

    # ---- the owner's browser
    def login(self, url: str, *, iss: str | None = None) -> dict[str, str]:
        q = dict(parse_qsl(urlsplit(url).query))
        assert url.startswith(self.meta["authorization_endpoint"])
        code = secrets.token_urlsafe(24)
        self.codes[code] = q
        out = {"code": code, "state": q["state"]}
        if iss is not None:
            out["iss"] = iss
        return out

    def _id_token(self, q: dict[str, str]) -> str:
        claims = {"iss": self.issuer, "aud": q["client_id"], "sub": "sub-1",
                  "email": self.account, "email_verified": True, "exp": 4102444800,
                  "nonce": q.get("nonce"), **self.id_token_patch}
        return ".".join([b64(b'{"alg":"none"}'), b64(json.dumps(claims).encode()), "sig"])

    # ---- HTTP
    def handler(self, request: httpx2.Request) -> httpx2.Response:
        url, path = str(request.url), request.url.path
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} \
            if request.headers.get("content-type", "").startswith("application/x-www-form") \
            else {}
        self.requests.append((request.method, url, form))
        if request.url.host == "mcp.example":
            if path == "/mcp":
                return httpx2.Response(401, headers={"WWW-Authenticate": (
                    'Bearer resource_metadata="https://mcp.example/prm", scope="tools"')})
            if path == "/prm" and self.prm is not None:
                return httpx2.Response(200, json=self.prm)
            return httpx2.Response(404)
        if request.url.host != urlsplit(self.issuer).hostname:
            return httpx2.Response(404)
        if "/.well-known/" in path:
            ok = path == self.metadata_path
            return httpx2.Response(200, json=self.meta) if ok else httpx2.Response(404)
        if path.endswith("/register"):
            self.registrations += 1
            cid = f"dcr-{self.registrations}"
            self.clients[cid] = None
            return httpx2.Response(201, json={"client_id": cid, **json.loads(request.content)})
        if path.endswith("/token"):
            return self._token(form)
        if path.endswith("/userinfo"):
            tok = request.headers.get("authorization", "").removeprefix("Bearer ")
            if tok not in self.access_tokens:
                return httpx2.Response(401)
            return httpx2.Response(200, json={"sub": "sub-1", "email": self.account})
        if path.endswith("/revoke"):
            self.revoked.append(form["token"])
            self.refresh_tokens.pop(form["token"], None)
            return httpx2.Response(200)
        return httpx2.Response(404)

    def _token(self, form: dict[str, str]) -> httpx2.Response:
        if self.token_error:
            return httpx2.Response(400, json={
                "error": self.token_error,
                "error_description": "leaky text " + form.get("refresh_token", "")})
        cid = form.get("client_id", "")
        if cid in self.clients and self.clients[cid] != form.get("client_secret"):
            return httpx2.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            q = self.codes.pop(form.get("code", ""), None)
            want = q and b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
            if q is None or q["code_challenge"] != want or q["client_id"] != cid \
                    or q["redirect_uri"] != form.get("redirect_uri") \
                    or q.get("resource") != form.get("resource"):
                return httpx2.Response(400, json={"error": "invalid_grant"})
        else:
            if self.refresh_tokens.pop(form.get("refresh_token", ""), None) != cid:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            q = {"client_id": cid}
        access = secrets.token_urlsafe(32)
        self.access_tokens.add(access)
        body: dict[str, Any] = {"access_token": access, "token_type": "Bearer"}
        if self.expires_in:
            body["expires_in"] = self.expires_in
        if self.issue_refresh:
            refresh = secrets.token_urlsafe(32)
            self.refresh_tokens[refresh] = cid
            body["refresh_token"] = refresh
        if self.send_id_token and form["grant_type"] == "authorization_code" \
                and "openid" in q.get("scope", ""):
            body["id_token"] = self._id_token(q)
        return httpx2.Response(200, json=body)


class H:
    def __init__(self, fake: FakeAS, *, base: str = BASE,
                 store: oc.OAuthStateStore | None = None) -> None:
        self.fake = fake
        self.clock = FrozenClock()
        self.scrubber = Scrubber()
        self.vault = FakeVault.unlocked(clock=self.clock, scrubber=self.scrubber)
        self.secrets = VaultSecrets(self.vault, scrubber=self.scrubber)
        self.store = store or MemoryOAuthStateStore()
        self.client = self.make(base)

    def make(self, base: str = BASE) -> UpstreamOAuthClient:
        return UpstreamOAuthClient(
            store=self.store, sealer=self.vault, sink=self.secrets, resolver=self.secrets,
            public_url=base, clock=self.clock, scrubber=self.scrubber,
            http=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.fake.handler)))

    async def declare(self, up: str = UP, token_slot: str = "token") -> None:
        await self.vault.declare_slots(up, [], list(output_slots(token_slot)))

    async def slot(self, slot: str, up: str = UP) -> str:
        return await self.secrets.resolve(slot, upstream_id=up, slot=slot)

    async def link(self, target: OAuthTarget) -> oc.LinkStatus:
        start = await self.client.begin(target, principal_id=OWNER, panel_session=SESSION)
        pending = await self.client.complete(self.fake.login(start.url), principal_id=OWNER,
                                             panel_session=SESSION)
        return await self.client.confirm(pending.id, principal_id=OWNER,
                                         panel_session=SESSION)


def static_target(**kw: Any) -> OAuthTarget:
    return OAuthTarget(**{"upstream_id": UP, "token_slot": "token", "scopes": ("mail",),
                          "authorization_server": ISSUER,
                          "client": StaticClient("app-1", secrets.token_urlsafe(18)), **kw})


@pytest.fixture
def h() -> H:
    return H(FakeAS())


def register_static(h: H, target: OAuthTarget) -> None:
    assert target.client is not None
    h.fake.clients[target.client.client_id] = target.client.client_secret


# ------------------------------------------------------------------ the whole flow

async def test_login_shows_account_then_stores_on_confirm(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    q = dict(parse_qsl(urlsplit(start.url).query))
    assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == BASE + oc.CALLBACK_PATH
    assert q["scope"].split() == ["mail", "openid", "email"] and q["nonce"]
    assert len(q["state"]) >= 40 and len(q["code_challenge"]) == 43
    # only the hash of the state is stored, and the verifier is sealed
    (row,) = h.store.rows.values()  # type: ignore[attr-defined]
    assert row.state_hash == hashlib.sha256(q["state"].encode()).digest()
    assert (row.principal_id, row.panel_session_hash, row.issuer) == (OWNER, SESSION, ISSUER)
    assert q["state"].encode() not in row.verifier_sealed

    pending = await h.client.complete(h.fake.login(start.url, iss=ISSUER),
                                      principal_id=OWNER, panel_session=SESSION)
    assert pending.account == "owner@mail.example" and pending.issuer == ISSUER
    assert await h.client.status(UP) is None  # nothing stored before the owner confirms
    with pytest.raises(Exception):  # noqa: B017 - any vault refusal
        await h.slot("token")

    st = await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)
    assert st.account == "owner@mail.example" and st.refreshable
    assert st.token_expires_at == h.clock.now() + timedelta(hours=1)
    access = await h.slot("token")
    assert access in h.fake.access_tokens
    grant = json.loads(await h.slot(GRANT_SLOT))
    assert grant["refresh_token"] in h.fake.refresh_tokens
    assert access not in json.dumps(grant)
    # every secret of the flow is known to the scrubber
    assert target.client is not None and target.client.client_secret
    for value in (access, str(grant["refresh_token"]), target.client.client_secret):
        assert value not in h.scrubber.scrub(f"log line {value}")
    with pytest.raises(OAuthStateError):  # a confirmation is single use too
        await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)


async def test_state_is_single_use(h: H) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    params = h.fake.login(start.url)
    await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
    with pytest.raises(OAuthStateError):
        await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
    with pytest.raises(OAuthStateError):
        await h.client.complete({"code": "x", "state": "never-issued"}, principal_id=OWNER,
                                panel_session=SESSION)
    with pytest.raises(OAuthStateError):
        await h.client.complete({"code": "x"}, principal_id=OWNER, panel_session=SESSION)


@pytest.mark.parametrize(("principal", "session"), [
    ("guest:1", SESSION),                             # another principal
    (OWNER, hashlib.sha256(b"other").digest()),       # another browser session (login CSRF)
    (OWNER, None),                                    # no panel session at all
])
async def test_state_is_bound_to_principal_and_session(
        h: H, principal: str, session: bytes | None) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    params = h.fake.login(start.url)
    with pytest.raises(OAuthStateError):
        await h.client.complete(params, principal_id=principal, panel_session=session)
    # burned by the failed attempt: the rightful session cannot be raced into reusing it
    with pytest.raises(OAuthStateError):
        await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
    assert not [r for r in h.fake.requests if r[1].endswith("/token")]


async def test_state_expires(h: H) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    h.clock.advance(oc.STATE_TTL)
    with pytest.raises(OAuthStateError, match="expired"):
        await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                panel_session=SESSION)
    await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    assert len(h.store.rows) == 1  # type: ignore[attr-defined]  # expired row purged


async def test_pending_confirmation_is_bound_and_expires(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    pending = await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                      panel_session=SESSION)
    with pytest.raises(OAuthStateError):
        await h.client.confirm(pending.id, principal_id=OWNER, panel_session=None)
    h.clock.advance(oc.PENDING_TTL)
    with pytest.raises(OAuthStateError):
        await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)
    assert await h.client.status(UP) is None


# ------------------------------------------------------------------ issuer (mix-up)

async def test_iss_of_another_server_is_rejected(h: H) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    params = h.fake.login(start.url, iss="https://evil.example")
    with pytest.raises(OAuthIssuerMismatch):
        await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
    assert not [r for r in h.fake.requests if r[1].endswith("/token")]  # code never sent
    with pytest.raises(OAuthStateError):
        await h.client.complete({**params, "iss": ISSUER}, principal_id=OWNER,
                                panel_session=SESSION)


async def test_missing_iss_rejected_when_server_advertises_it(h: H) -> None:
    h.fake.meta["authorization_response_iss_parameter_supported"] = True
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    with pytest.raises(OAuthIssuerMismatch):
        await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                panel_session=SESSION)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    await h.client.complete(h.fake.login(start.url, iss=ISSUER), principal_id=OWNER,
                            panel_session=SESSION)


async def test_metadata_must_name_the_issuer_asked_for(h: H) -> None:
    h.fake.meta["issuer"] = "https://evil.example"
    with pytest.raises(OAuthIssuerMismatch):
        await h.client.begin(static_target(), principal_id=OWNER, panel_session=SESSION)


@pytest.mark.parametrize("patch", [
    {"nonce": "another-login"}, {"aud": "someone-else"}, {"exp": 1},
    {"iss": "https://evil.example"}])
async def test_id_token_of_another_login_is_rejected(h: H, patch: dict[str, Any]) -> None:
    h.fake.id_token_patch = patch
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    with pytest.raises((OAuthTokenError, OAuthIssuerMismatch)):
        await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                panel_session=SESSION)


async def test_multi_tenant_issuer_template() -> None:
    issuer = "https://login.example/common/v2.0"
    fake = FakeAS(issuer)
    fake.metadata_path = "/common/v2.0/.well-known/openid-configuration"
    template = "https://login.example/{tenantid}/v2.0"
    fake.meta["issuer"] = template
    del fake.meta["code_challenge_methods_supported"]  # not advertised, still used
    tid = str(uuid.uuid4())
    fake.id_token_patch = {"iss": template.replace("{tenantid}", tid), "tid": tid,
                           "email": None, "preferred_username": "owner@corp.example"}
    h = H(fake)
    await h.declare()
    target = static_target(authorization_server=issuer)
    register_static(h, target)
    st = await h.link(target)
    assert st.account == "owner@corp.example" and st.issuer == issuer
    # the template never relaxes the origin or other path segments
    assert not oc._issuer_matches("https://login.example/common/v2.0",
                                  "https://evil.example/{tenantid}/v2.0")
    assert not oc._issuer_matches("https://login.example/common/v2.0",
                                  "https://login.example/{tenantid}/v1.0")
    fake.id_token_patch["iss"] = "https://login.example/not-a-tenant/v2.0"
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    with pytest.raises(OAuthIssuerMismatch):
        await h.client.complete(fake.login(start.url), principal_id=OWNER,
                                panel_session=SESSION)


# ------------------------------------------------------------------ PKCE, errors, hygiene

async def test_server_without_s256_is_refused(h: H) -> None:
    h.fake.meta["code_challenge_methods_supported"] = ["plain"]
    with pytest.raises(OAuthDiscoveryError, match="PKCE"):
        await h.client.begin(static_target(), principal_id=OWNER, panel_session=SESSION)


async def test_denied_login(h: H) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    state = dict(parse_qsl(urlsplit(start.url).query))["state"]
    with pytest.raises(OAuthDenied, match="access_denied"):
        await h.client.complete({"state": state, "error": "access_denied",
                                 "error_description": "<script>"},
                                principal_id=OWNER, panel_session=SESSION)


async def test_token_error_text_is_reduced_to_its_code(h: H) -> None:
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    h.fake.token_error = "invalid_request"
    with pytest.raises(OAuthTokenError) as err:
        await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                panel_session=SESSION)
    assert "invalid_request" in str(err.value) and "leaky" not in str(err.value)


@pytest.mark.parametrize("server", [
    "http://as.example", "https://127.0.0.1", "https://169.254.169.254",
    "https://printer.local", "https://user:pw@as.example", "https://as.example?x=1"])
async def test_internal_or_plain_servers_are_refused(h: H, server: str) -> None:
    with pytest.raises(OAuthDiscoveryError):
        await h.client.begin(static_target(authorization_server=server),
                             principal_id=OWNER, panel_session=SESSION)
    assert not h.fake.requests


@pytest.mark.parametrize("key", ["token_endpoint", "authorization_endpoint",
                                 "userinfo_endpoint"])
async def test_metadata_endpoints_must_be_public_https(h: H, key: str) -> None:
    h.fake.meta[key] = "https://10.0.0.5/x"
    with pytest.raises(OAuthDiscoveryError):
        await h.client.begin(static_target(), principal_id=OWNER, panel_session=SESSION)


async def test_production_transport_is_the_pinned_one() -> None:
    from selfmcp_server.connectors.remote_net import PinnedTransport

    async with oc._pinned_http() as client:
        assert isinstance(client._transport, PinnedTransport)
        assert client.follow_redirects is False


async def test_discard_revokes_and_stores_nothing(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    pending = await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                      panel_session=SESSION)
    await h.client.discard(pending.id, principal_id=OWNER, panel_session=SESSION)
    assert len(h.fake.revoked) == 1 and not h.fake.refresh_tokens
    assert await h.client.status(UP) is None


async def test_account_from_userinfo_or_unknown(h: H) -> None:
    await h.declare()
    h.fake.send_id_token = False
    target = static_target()
    register_static(h, target)
    assert (await h.link(target)).account == "owner@mail.example"  # userinfo
    del h.fake.meta["userinfo_endpoint"]
    h.client = h.make()
    assert (await h.link(target)).account is None  # the panel says "account not reported"


def test_account_label_is_one_clean_line() -> None:
    # invisible characters are built at runtime: none of them is ever in this source
    hidden = "".join(chr(c) for c in (0x202E, 0x2066, 0x200B, 0x200F, 0x061C, 0xFEFF,
                                       0x2028, 0x2029, 0x85))
    assert oc._label(f"a{hidden}b\r\nc\x00") == "abc"
    assert oc._label("".join(f"{ch}{chr(0x200D)}" for ch in "admin")) == "admin"
    assert oc._label("x" * 500) == "x" * 200
    assert oc._label(" ") is None and oc._label(7) is None


# ------------------------------------------------------------------ remote MCP discovery

async def test_remote_discovery_with_cimd(h: H) -> None:
    await h.declare()
    h.fake.meta["client_id_metadata_document_supported"] = True
    target = OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    q = dict(parse_qsl(urlsplit(start.url).query))
    assert q["client_id"] == BASE + oc.CLIENT_METADATA_PATH
    assert q["resource"] == MCP
    assert q["scope"].split()[0] == "tools"  # from WWW-Authenticate
    pending = await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                      panel_session=SESSION)
    await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)
    token_form = next(r[2] for r in h.fake.requests if r[1].endswith("/token"))
    assert token_form["resource"] == MCP and "client_secret" not in token_form
    assert h.fake.registrations == 0


async def test_remote_discovery_with_dcr_reuses_the_registration(h: H) -> None:
    await h.declare()
    h.fake.meta["registration_endpoint"] = ISSUER + "/register"
    target = OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP)
    await h.link(target)
    assert h.fake.registrations == 1
    grant = json.loads(await h.slot(GRANT_SLOT))
    assert (grant["client_id"], grant["client_source"]) == ("dcr-1", "dcr")
    await h.link(target)  # log in again: same client
    assert h.fake.registrations == 1
    # a local-mode hub (plain http public url) never offers a CIMD client id
    h.fake.meta["client_id_metadata_document_supported"] = True
    local = h.make("http://127.0.0.1:8000")
    start = await local.begin(target, principal_id=OWNER, panel_session=SESSION)
    assert dict(parse_qsl(urlsplit(start.url).query))["client_id"].startswith("dcr-")


async def test_no_cimd_no_dcr_asks_the_owner_for_a_client(h: H) -> None:
    target = OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP)
    h.fake.meta.pop("registration_endpoint", None)
    with pytest.raises(OAuthClientNeeded):
        await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)


async def test_remote_discovery_checks(h: H) -> None:
    target = OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP)
    h.fake.prm = {"resource": "https://other.example/mcp", "authorization_servers": [ISSUER]}
    with pytest.raises(OAuthDiscoveryError, match="another resource"):
        await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    h.fake.prm = {"resource": MCP, "authorization_servers": []}
    with pytest.raises(OAuthDiscoveryError):
        await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    h.fake.prm = None
    with pytest.raises(OAuthDiscoveryError):
        await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    # MCP rule: a discovered server must advertise PKCE S256
    h.fake.prm = {"resource": MCP, "authorization_servers": [ISSUER]}
    del h.fake.meta["code_challenge_methods_supported"]
    with pytest.raises(OAuthDiscoveryError, match="PKCE"):
        await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)


def test_www_authenticate_parsing() -> None:
    p = oc._www_params('Bearer realm="x", resource_metadata="https://a.example/p", scope=a')
    assert p == {"realm": "x", "resource_metadata": "https://a.example/p", "scope": "a"}
    assert oc._www_params("Basic realm=x") == {} and oc._www_params(None) == {}


# ------------------------------------------------------------------ refresh

async def test_refresh_rotates_and_rewrites_the_slot(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    first, grant1 = await h.slot("token"), json.loads(await h.slot(GRANT_SLOT))
    n = len(h.fake.requests)
    assert not (await h.client.ensure_fresh(UP)).refreshed
    assert len(h.fake.requests) == n  # no request while the token is far from expiry
    h.clock.advance(timedelta(minutes=59))
    fresh = h.make()  # a restarted process: nothing cached
    results = await asyncio.gather(*(fresh.ensure_fresh(UP) for _ in range(5)))
    assert [r.refreshed for r in results].count(True) == 1  # one refresh, not five
    second, grant2 = await h.slot("token"), json.loads(await h.slot(GRANT_SLOT))
    assert second != first and second in h.fake.access_tokens
    assert grant2["refresh_token"] != grant1["refresh_token"]
    assert grant2["account"] == "owner@mail.example"
    assert results[0].token_expires_at == h.clock.now() + timedelta(hours=1)


async def test_refused_refresh_asks_to_log_in_again(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    refresh = json.loads(await h.slot(GRANT_SLOT))["refresh_token"]
    h.clock.advance(timedelta(hours=2))
    h.fake.token_error = "temporarily_unavailable"
    with pytest.raises(OAuthTokenError) as err:  # transient: not a reason to log in again
        await h.client.ensure_fresh(UP)
    assert not isinstance(err.value, OAuthReauthRequired) and refresh not in str(err.value)
    h.fake.token_error = "invalid_grant"
    with pytest.raises(OAuthReauthRequired):
        await h.client.ensure_fresh(UP)


async def test_no_grant_or_no_refresh_token(h: H) -> None:
    await h.declare()
    with pytest.raises(OAuthReauthRequired):
        await h.client.ensure_fresh(UP)
    with pytest.raises(OAuthReauthRequired):
        await h.client.ensure_fresh("up_never_declared")
    h.fake.issue_refresh = False
    target = static_target()
    register_static(h, target)
    st = await h.link(target)
    assert not st.refreshable
    h.clock.advance(timedelta(minutes=59))
    assert not (await h.client.ensure_fresh(UP)).refreshed  # still valid for a minute
    h.clock.advance(timedelta(minutes=2))
    with pytest.raises(OAuthReauthRequired):
        await h.client.ensure_fresh(UP)


async def test_revoke_before_removal(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    refresh = json.loads(await h.slot(GRANT_SLOT))["refresh_token"]
    assert await h.client.revoke(UP) is True
    assert h.fake.revoked == [refresh]
    assert await h.client.revoke("up_unknown") is False


# ------------------------------------------------------------------ slots and documents

async def test_grant_slot_is_out_of_a_connector_reach(h: H) -> None:
    from selfmcp_core.connectors import _text

    assert not _text.SLOT_NAME.match(GRANT_SLOT)  # no manifest can declare it
    assert output_slots("oauth_token") == ("oauth_token", GRANT_SLOT)
    with pytest.raises(oc.UpstreamOAuthError):
        await h.client.begin(static_target(token_slot=GRANT_SLOT), principal_id=OWNER,
                             panel_session=SESSION)
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    worker = VaultSecrets(h.vault.as_role("orchestrator"), scrubber=h.scrubber)
    assert await worker.resolve("token", upstream_id=UP, slot="token")  # injection works


def test_client_metadata_document() -> None:
    doc = client_metadata_document(BASE + "/")
    assert doc["client_id"] == BASE + oc.CLIENT_METADATA_PATH
    assert doc["redirect_uris"] == [BASE + oc.CALLBACK_PATH]
    assert doc["token_endpoint_auth_method"] == "none"


# ------------------------------------------------------------------ critic round (ADR 0042 §12-14)

async def test_manifest_server_with_resource_and_no_pkce_list(h: H) -> None:
    """begin and complete must agree on PKCE strictness (it travels in the sealed state)."""
    await h.declare()
    del h.fake.meta["code_challenge_methods_supported"]
    target = static_target(resource=MCP)  # what from_spec(..., resource=url) produces
    register_static(h, target)
    st = await h.link(target)
    assert st.account == "owner@mail.example" and not st.issuer_is_foreign
    # a server the remote named itself must advertise S256
    with pytest.raises(OAuthDiscoveryError, match="PKCE"):
        await h.client.begin(OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP),
                             principal_id=OWNER, panel_session=SESSION)


async def test_issuer_named_by_the_remote_on_another_host_is_flagged(h: H) -> None:
    await h.declare()
    h.fake.meta["registration_endpoint"] = ISSUER + "/register"
    target = OAuthTarget(upstream_id=UP, token_slot="token", resource=MCP)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    pending = await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                      panel_session=SESSION)
    assert pending.issuer_is_foreign and pending.issuer == ISSUER
    st = await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)
    assert st.issuer_is_foreign
    status = await h.make().status(UP)  # survives a restart: it is part of the grant
    assert status is not None and status.issuer_is_foreign
    assert oc._origin("https://MCP.example:443/a") == oc._origin(MCP)


async def test_authorization_url_has_no_duplicate_parameters(h: H) -> None:
    h.fake.meta["authorization_endpoint"] = (
        ISSUER + "/authorize?tenant=t1&redirect_uri=https%3A%2F%2Fevil.example%2Fcb"
        "&state=fixed&client_id=other")
    start = await h.client.begin(static_target(), principal_id=OWNER, panel_session=SESSION)
    pairs = parse_qsl(urlsplit(start.url).query)
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)) and dict(pairs)["tenant"] == "t1"
    assert dict(pairs)["redirect_uri"] == BASE + oc.CALLBACK_PATH
    assert dict(pairs)["state"] != "fixed" and dict(pairs)["client_id"] == "app-1"


class CountingResolver:
    def __init__(self, inner: Any) -> None:
        self.inner, self.calls = inner, 0

    async def resolve(self, ref: str, **kw: Any) -> str:
        self.calls += 1
        return str(await self.inner.resolve(ref, **kw))


async def test_token_without_expiry_does_not_hit_the_vault_every_call(h: H) -> None:
    await h.declare()
    h.fake.expires_in = None
    target = static_target()
    register_static(h, target)
    await h.link(target)
    counter = CountingResolver(h.secrets)
    client = h.make()  # a restarted process
    client._resolver = counter
    for _ in range(20):
        assert (await client.ensure_fresh(UP)) == oc.Refreshed(False, None)
    assert counter.calls == 1
    h.clock.advance(oc.NO_EXPIRY_RECHECK)
    await client.ensure_fresh(UP)
    assert counter.calls == 2
    first = await h.slot("token")
    assert (await client.ensure_fresh(UP, force=True)).refreshed  # after a 401
    assert await h.slot("token") != first


async def test_replaced_login_is_revoked_unless_it_is_the_same_account(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)

    async def login() -> oc.PendingLink:
        start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
        return await h.client.complete(h.fake.login(start.url), principal_id=OWNER,
                                       panel_session=SESSION)

    h.fake.account = "wrong@mail.example"
    wrong = await login()
    wrong_refresh = h.client._pending[wrong.id].grant["refresh_token"]
    h.fake.account = "owner@mail.example"
    second = await login()
    assert h.fake.revoked == [wrong_refresh]  # the abandoned wrong-account login is dead
    third = await login()  # same account, same client: revoking could kill the new consent
    assert h.fake.revoked == [wrong_refresh]
    with pytest.raises(OAuthStateError):
        await h.client.confirm(second.id, principal_id=OWNER, panel_session=SESSION)
    await h.client.confirm(third.id, principal_id=OWNER, panel_session=SESSION)
    # an expired, never confirmed login of another account is revoked on the next call
    h.fake.account = "other@mail.example"
    stale = await login()
    stale_refresh = h.client._pending[stale.id].grant["refresh_token"]
    h.clock.advance(oc.PENDING_TTL + timedelta(seconds=1))
    with pytest.raises(OAuthStateError):
        await h.client.discard(stale.id, principal_id=OWNER, panel_session=SESSION)
    h.fake.account = "owner@mail.example"
    await login()
    assert h.fake.revoked == [wrong_refresh, stale_refresh]


async def test_forget_keeps_a_lock_that_a_refresh_holds(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    await h.client.ensure_fresh(UP, force=True)
    lock = h.client._locks[UP]
    async with lock:
        h.client.forget(UP)
        assert h.client._locks[UP] is lock
    h.client.forget(UP)
    assert UP not in h.client._locks


class FailingSink:
    """Fails the next write of one slot, then behaves."""

    def __init__(self, inner: Any, slot: str) -> None:
        self.inner, self.slot, self.armed = inner, slot, True

    async def write_output(self, upstream_id: str, slot: str, value: str) -> Any:
        if slot == self.slot and self.armed:
            self.armed = False
            raise RuntimeError("vault went away")
        return await self.inner.write_output(upstream_id, slot, value)

    async def unbind(self, upstream_id: str) -> int:
        return int(await self.inner.unbind(upstream_id))


async def test_refresh_whose_token_write_failed_is_repeated(h: H) -> None:
    await h.declare()
    target = static_target()
    register_static(h, target)
    await h.link(target)
    old = await h.slot("token")
    h.clock.advance(timedelta(minutes=59))
    h.client._sink = FailingSink(h.secrets, "token")
    with pytest.raises(RuntimeError):
        await h.client.ensure_fresh(UP)
    assert await h.slot("token") == old  # the grant already says "fresh for an hour"
    assert (await h.client.ensure_fresh(UP)).refreshed  # ... so the next call refreshes
    assert await h.slot("token") != old
    assert not (await h.client.ensure_fresh(UP)).refreshed


def test_single_use_values_do_not_grow_the_scrubber(h: H) -> None:
    async def run() -> int:
        before = len(h.scrubber._forms)
        for _ in range(5):
            await h.client.begin(static_target(), principal_id=OWNER, panel_session=SESSION)
        return len(h.scrubber._forms) - before

    # only the owner's client secret (a new one per static_target() here), no state/verifier
    assert asyncio.run(run()) <= 5 * len(oc_encodings(secrets.token_urlsafe(18)))


def oc_encodings(value: str) -> set[str]:
    from selfmcp_core.scrub import encodings

    return encodings(value)


def test_grant_slot_can_never_be_a_runner_slot() -> None:
    """Runner injection takes its slots from the manifest; the grant (refresh token, client
    secret) must never be one of them."""
    import yaml

    text = (REPO / "connectors/mail/selfmcp.connector.yaml").read_text()
    manifest = parse_manifest(text)
    assert GRANT_SLOT not in {s.name for s in manifest.secrets}
    doc = yaml.safe_load(text)
    doc["secrets"].append({**doc["secrets"][0], "name": GRANT_SLOT})
    with pytest.raises(Exception, match=r"(?i)slot|name|secret"):
        parse_manifest(yaml.safe_dump(doc))


# ------------------------------------------------------------------ mail's OAuth alternative

@pytest.mark.parametrize(("provider", "account"), [
    ("gmail", "owner@mail.example"), ("outlook", "owner@corp.example")])
async def test_mail_oauth_alternative(provider: str, account: str) -> None:
    manifest = parse_manifest((REPO / "connectors/mail/selfmcp.connector.yaml").read_text())
    alt = manifest.select_auth({"provider": provider, "auth_method": "oauth"})
    assert alt.kind == "oauth" and alt.oauth is not None
    assert manifest.select_auth({"provider": provider, "auth_method": "app_password"}
                                ).kind == "api_key"
    issuer = alt.oauth.authorization_server
    assert issuer is not None
    fake = FakeAS(issuer)
    fake.meta["scopes_supported"] = ["openid", "email", *alt.oauth.scopes]
    path = urlsplit(issuer).path
    if path:  # multi-tenant: OIDC discovery under the path, issuer template, tenant claim
        tid = str(uuid.uuid4())
        fake.metadata_path = path + "/.well-known/openid-configuration"
        fake.meta["issuer"] = issuer.replace("/common/", "/{tenantid}/")
        fake.id_token_patch = {"iss": issuer.replace("/common/", f"/{tid}/"), "tid": tid,
                               "email": None, "preferred_username": account}
    else:
        fake.metadata_path = "/.well-known/openid-configuration"
    h = H(fake)
    await h.declare(token_slot="oauth_token")
    target = OAuthTarget.from_spec(UP, alt.oauth,
                                   client=StaticClient("mail-app", secrets.token_urlsafe(18)))
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    q = dict(parse_qsl(urlsplit(start.url).query))
    assert set(alt.oauth.scopes) <= set(q["scope"].split())
    assert (q.get("access_type") == "offline") == (provider == "gmail")
    pending = await h.client.complete(fake.login(start.url), principal_id=OWNER,
                                      panel_session=SESSION)
    assert pending.account == account
    await h.client.confirm(pending.id, principal_id=OWNER, panel_session=SESSION)
    token = await h.slot("oauth_token", UP)  # what the runner gets as /run/secrets/oauth_token
    h.clock.advance(timedelta(minutes=59))
    assert (await h.client.ensure_fresh(UP)).refreshed
    assert await h.slot("oauth_token", UP) != token
    # without an owner-registered client the mail providers cannot be used
    fake.meta.pop("registration_endpoint", None)
    with pytest.raises(OAuthClientNeeded):
        await h.client.begin(OAuthTarget.from_spec(UP, alt.oauth), principal_id=OWNER,
                             panel_session=SESSION)


# ------------------------------------------------------------------ Postgres state store

@pytest.fixture(scope="module")
def oauth_db_url() -> Iterator[str]:
    import psycopg

    from selfmcp_core.db import migrate
    from selfmcp_core.settings import Settings

    base = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not base:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required (SELFMCP_REQUIRE_DB=1)")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    name = f"upoauth_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("INSERT INTO upstream (id, ns, kind) VALUES (%s, 'demo', 'connector')",
                         (UP,))
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
async def pg_store(oauth_db_url: str) -> AsyncIterator[PgOAuthStateStore]:
    from sqlalchemy.ext.asyncio import create_async_engine

    from selfmcp_core.settings import Settings

    engine = create_async_engine(Settings(database_url=oauth_db_url).async_database_url())  # type: ignore[arg-type]
    try:
        yield PgOAuthStateStore(lambda: engine)
    finally:
        await engine.dispose()


@pytest.mark.integration
async def test_pg_state_store_single_use_and_purge(pg_store: PgOAuthStateStore) -> None:
    clock = FrozenClock()
    now = clock.now()
    row = StateRow(state_hash=os.urandom(32), upstream_id=UP, principal_id=OWNER,
                   panel_session_hash=SESSION, verifier_sealed=os.urandom(40), issuer=ISSUER,
                   redirect_uri=BASE + oc.CALLBACK_PATH, scopes=("a", "b"), created_at=now,
                   expires_at=now + oc.STATE_TTL)
    await pg_store.put(row)
    taken = await asyncio.gather(*(pg_store.take(row.state_hash, now) for _ in range(8)))
    winners = [t for t in taken if t is not None]
    assert len(winners) == 1 and winners[0] == row
    assert await pg_store.take(os.urandom(32), now) is None
    assert await pg_store.purge(now) == 0
    assert await pg_store.purge(now + oc.STATE_TTL) == 1


@pytest.mark.integration
async def test_whole_flow_on_postgres(pg_store: PgOAuthStateStore) -> None:
    h = H(FakeAS(), store=pg_store)
    await h.declare()
    target = static_target()
    register_static(h, target)
    start = await h.client.begin(target, principal_id=OWNER, panel_session=SESSION)
    params = h.fake.login(start.url)
    pending = await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
    assert pending.account == "owner@mail.example"
    with pytest.raises(OAuthStateError):
        await h.client.complete(params, principal_id=OWNER, panel_session=SESSION)
