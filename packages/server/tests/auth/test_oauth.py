"""OAuth 2.1 AS: metadata, replayed client flows, PKCE, resource, rotation, CSRF, limits."""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from .conftest import BASE, PASSWORD, SAME_ORIGIN, Harness, pkce_pair
from .flows import CLAUDE_WEB_CALLBACK, FLOWS, Flow


def setup_client(h: Harness, flow: Flow) -> tuple[str, str | None]:
    if flow.kind == "cimd":
        h.web.serve(flow.doc["client_id"], flow.doc)
        return flow.doc["client_id"], None
    reg = h.register(**flow.doc)
    return reg["client_id"], reg.get("client_secret")


def exchange(h: Harness, client_id: str, code: str, verifier: str, redirect_uri: str,
             secret: str | None = None, **extra: str):
    form = {"grant_type": "authorization_code", "client_id": client_id, "code": code,
            "code_verifier": verifier, "redirect_uri": redirect_uri,
            "resource": f"{BASE}/mcp", **extra}
    if secret:
        form["client_secret"] = secret
    return h.token(**form)


def full_grant(h: Harness, flow: Flow = FLOWS[0], **kw):
    client_id, secret = setup_client(h, flow)
    code, verifier = h.authorize(client_id, flow.redirect_uri, **kw)
    r = exchange(h, client_id, code, verifier, flow.redirect_uri, secret)
    assert r.status_code == 200, r.text
    return client_id, secret, r.json()


# ---------------------------------------------------------------- metadata
def test_metadata_documents(make_harness):
    h = make_harness()
    md = h.client.get("/.well-known/oauth-authorization-server").json()
    assert md["issuer"] == BASE
    assert md["code_challenge_methods_supported"] == ["S256"]
    assert md["client_id_metadata_document_supported"] is True
    assert md["authorization_response_iss_parameter_supported"] is True
    assert set(md["token_endpoint_auth_methods_supported"]) == {"none", "client_secret_post"}
    assert md["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert "admin" not in md["scopes_supported"] and "mcp" in md["scopes_supported"]
    assert h.client.get("/.well-known/openid-configuration").json() == md
    prm = h.client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == f"{BASE}/mcp" and prm["authorization_servers"] == [BASE]
    assert prm["bearer_methods_supported"] == ["header"]
    assert h.client.get("/.well-known/oauth-protected-resource").json() == prm


# ---------------------------------------------------------------- replayed flows
@pytest.mark.parametrize("flow", FLOWS, ids=[f.name for f in FLOWS])
def test_replayed_flow(make_harness, flow: Flow):
    h = make_harness()
    h.bootstrap_owner()
    client_id, secret = setup_client(h, flow)
    verifier, challenge = pkce_pair()
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": flow.redirect_uri,
              "code_challenge": challenge, "code_challenge_method": "S256", "state": "s1",
              "resource": f"{BASE}/mcp", "scope": "mcp"}
    page, _ = h.open_consent(params)
    assert ("Verified app" in page.text) is flow.verified
    assert ("Unverified app" in page.text) is (not flow.verified)
    want_preset = "full" if flow.verified else "read-only"
    assert re.search(rf'name="preset" value="{want_preset}"\s+checked', page.text)
    assert re.search(rf'value="{flow.default_mode}" selected', page.text)
    if flow.kind == "cimd":
        assert "claude.ai" in page.text
    elif flow.verified:  # DCR verified by its claude.ai return address (review #3)
        assert "(verified by its return address, self-registered)" in page.text
        assert "(chosen by the app, not verified)" in page.text
    else:
        assert "self-registered, unverified" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"

    code, verifier = h.authorize(client_id, flow.redirect_uri, mode=flow.default_mode)
    if secret:  # confidential DCR client must authenticate
        assert exchange(h, client_id, code, verifier, flow.redirect_uri).status_code == 401
        code, verifier = h.authorize(client_id, flow.redirect_uri, mode=flow.default_mode)
    r = exchange(h, client_id, code, verifier, flow.redirect_uri, secret)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == 3600
    assert body["access_token"].startswith("smcp_at_")
    assert body["refresh_token"].startswith("smcp_rt_")
    me = h.whoami(body["access_token"]).json()
    assert me["family"] == flow.family and me["mode"] == flow.default_mode
    assert me["token_kind"] == "oauth" and "mcp" in me["scopes"]

    form = {"grant_type": "refresh_token", "client_id": client_id,
            "refresh_token": body["refresh_token"]}
    if secret:
        form["client_secret"] = secret
    r2 = h.token(**form)
    assert r2.status_code == 200, r2.text
    new = r2.json()
    assert new["refresh_token"] != body["refresh_token"]
    assert h.whoami(new["access_token"]).json()["connection_id"] == me["connection_id"]


def test_sdk_client_flow(make_harness):
    """The MCP SDK's own OAuth client (DCR, PRM discovery, PKCE, resource) against our AS."""
    httpx2 = pytest.importorskip("httpx2")
    from mcp.client.auth.oauth2 import OAuthClientProvider
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    h = make_harness()
    if h.kind != "memory":
        pytest.skip("drives the app through an in-process ASGI transport (memory store)")
    h.bootstrap_owner()
    app = h.client.app
    result: dict[str, AuthorizationCodeResult] = {}

    class Mem:
        tokens = None
        info = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, t):
            self.tokens = t

        async def get_client_info(self):
            return self.info

        async def set_client_info(self, i):
            self.info = i

    async def on_redirect(url: str) -> None:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                      base_url=BASE) as browser:
            r = await browser.get(url)
            assert r.status_code == 200, r.text
            txn = re.search(r'name="txn" value="([^"]+)"', r.text).group(1)
            r = await browser.post("/oauth/authorize", headers=SAME_ORIGIN, data={
                "txn": txn, "password": PASSWORD, "totp": h.totp(), "preset": "full",
                "mode": "compact", "label": "sdk", "action": "approve"})
            assert r.status_code == 302, r.text
            q = parse_qs(urlsplit(r.headers["location"]).query)
            result["r"] = AuthorizationCodeResult(code=q["code"][0], state=q["state"][0],
                                                  iss=q["iss"][0])

    async def on_callback() -> AuthorizationCodeResult:
        return result["r"]

    provider = OAuthClientProvider(
        server_url=f"{BASE}/mcp",
        client_metadata=OAuthClientMetadata(client_name="SDK test",
                                            redirect_uris=["http://127.0.0.1:9/callback"],
                                            grant_types=["authorization_code", "refresh_token"],
                                            response_types=["code"],
                                            token_endpoint_auth_method="none"),
        storage=Mem(), redirect_handler=on_redirect, callback_handler=on_callback)

    async def run() -> dict:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE,
                                      auth=provider) as c:
            r = await c.get(f"{BASE}/mcp/")
            assert r.status_code == 200, r.text
            return r.json()

    me = h.client.portal.call(run)
    assert me["label"] == "sdk" and me["token_kind"] == "oauth"


# ---------------------------------------------------------------- refresh rotation
def test_refresh_reuse_revokes_family(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _, first = full_grant(h)
    rt = {"grant_type": "refresh_token", "client_id": client_id}
    second = h.token(**rt, refresh_token=first["refresh_token"]).json()
    assert h.whoami(second["access_token"]).status_code == 200
    replay = h.token(**rt, refresh_token=first["refresh_token"])
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    assert h.whoami(second["access_token"]).status_code == 401   # family revoked
    assert h.whoami(first["access_token"]).status_code == 401
    r = h.token(**rt, refresh_token=second["refresh_token"])
    assert r.json()["error"] == "invalid_grant"
    if h.kind == "memory":
        assert any(e["kind"] == "refresh_reuse" for e in h.svc.store.events)


def test_refresh_expiry_and_client_binding(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _, tok = full_grant(h)
    other = h.register(client_name="Other", redirect_uris=["http://127.0.0.1/cb"])
    r = h.token(grant_type="refresh_token", client_id=other["client_id"],
                refresh_token=tok["refresh_token"])
    assert r.json()["error"] == "invalid_grant"
    h.clock.advance(timedelta(days=31))
    r = h.token(grant_type="refresh_token", client_id=client_id,
                refresh_token=tok["refresh_token"])
    assert r.json()["error"] == "invalid_grant"


def test_access_token_expires(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    _, _, tok = full_grant(h)
    h.clock.advance(timedelta(seconds=3601))
    assert h.whoami(tok["access_token"]).status_code == 401


def test_scope_narrowing(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _, tok = full_grant(h, extra={"scope": "notes:read notes:write"})
    assert tok["scope"] == "notes:read notes:write"
    r = h.token(grant_type="refresh_token", client_id=client_id,
                refresh_token=tok["refresh_token"], scope="notes:read")
    assert r.json()["scope"] == "notes:read"
    r = h.token(grant_type="refresh_token", client_id=client_id,
                refresh_token=r.json()["refresh_token"], scope="send")
    assert r.json()["error"] == "invalid_scope"


def test_read_only_grant(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    _, _, tok = full_grant(h, preset="read-only")
    assert h.whoami(tok["access_token"]).json()["scopes"] == ["notes:read", "tools:read"]


# ---------------------------------------------------------------- resource / PKCE / codes
def _params(client_id: str, redirect: str, **over: str) -> dict[str, str]:
    _, challenge = pkce_pair()
    p = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
         "code_challenge": challenge, "code_challenge_method": "S256", "state": "st",
         "resource": f"{BASE}/mcp"}
    p.update(over)
    return {k: v for k, v in p.items() if v != ""}


def _redirect_error(h: Harness, params: dict[str, str]) -> dict[str, list[str]]:
    r = h.client.get("/oauth/authorize?" + urlencode(params), follow_redirects=False)
    assert r.status_code == 302, r.text
    return parse_qs(urlsplit(r.headers["location"]).query)


def test_resource_mismatch_invalid_target(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    q = _redirect_error(h, _params(reg["client_id"], "http://127.0.0.1:5000/cb",
                                   resource="https://evil.example/mcp"))
    assert q["error"] == ["invalid_target"] and q["state"] == ["st"] and q["iss"] == [BASE]
    code, verifier = h.authorize(reg["client_id"], "http://127.0.0.1:5000/cb")
    r = exchange(h, reg["client_id"], code, verifier, "http://127.0.0.1:5000/cb",
                 resource="https://evil.example/mcp")
    assert r.status_code == 400 and r.json()["error"] == "invalid_target"
    client_id, _, tok = full_grant(h)
    r = h.token(grant_type="refresh_token", client_id=client_id,
                refresh_token=tok["refresh_token"], resource="https://evil.example/mcp")
    assert r.json()["error"] == "invalid_target"


def test_resource_with_trailing_slash_accepted(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    _, _, tok = full_grant(h, extra={"resource": f"{BASE}/mcp/"})
    assert h.whoami(tok["access_token"]).status_code == 200


@pytest.mark.parametrize("over", [{"code_challenge": ""}, {"code_challenge_method": "plain"},
                                  {"code_challenge_method": ""}, {"code_challenge": "short"}])
def test_pkce_required(make_harness, over):
    h = make_harness()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    q = _redirect_error(h, _params(reg["client_id"], "http://127.0.0.1/cb", **over))
    assert q["error"] == ["invalid_request"]


def test_response_type_and_scope_errors(make_harness):
    h = make_harness()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    q = _redirect_error(h, _params(reg["client_id"], "http://127.0.0.1/cb", response_type="token"))
    assert q["error"] == ["unsupported_response_type"]
    q = _redirect_error(h, _params(reg["client_id"], "http://127.0.0.1/cb", scope="openid"))
    assert q["error"] == ["invalid_scope"]


def test_code_rules(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    cid, ru = reg["client_id"], "http://127.0.0.1:7/cb"
    code, verifier = h.authorize(cid, ru)
    assert exchange(h, cid, code, "x" * 50, ru).json()["error"] == "invalid_grant"  # PKCE
    assert exchange(h, cid, code, verifier, ru).json()["error"] == "invalid_grant"  # used
    code, verifier = h.authorize(cid, ru)
    assert exchange(h, cid, code, verifier, "http://127.0.0.1:8/cb").json()["error"] == \
        "invalid_grant"  # redirect mismatch
    code, verifier = h.authorize(cid, ru)
    h.clock.advance(timedelta(seconds=61))
    assert exchange(h, cid, code, verifier, ru).json()["error"] == "invalid_grant"  # expired
    code, verifier = h.authorize(cid, ru)
    other = h.register(redirect_uris=["http://127.0.0.1/cb"])
    assert exchange(h, other["client_id"], code, verifier, ru).json()["error"] == \
        "invalid_grant"  # other client
    assert exchange(h, cid, code, verifier, ru).status_code == 400  # consumed by the attempt
    assert h.token(grant_type="password", client_id=cid).json()["error"] == \
        "unsupported_grant_type"
    assert h.token(grant_type="authorization_code", client_id="dcr_nope", code="x"
                   ).status_code == 401
    r = h.client.post("/oauth/token", json={"grant_type": "authorization_code"})
    assert r.json()["error"] == "invalid_request"


@pytest.mark.parametrize("case", ["unknown-client", "bad-redirect", "no-redirect-ambiguous"])
def test_errors_before_redirect_render_page(make_harness, case):
    h = make_harness()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb", "https://app.example/cb"])
    params = _params(reg["client_id"], "https://evil.example/cb")
    if case == "unknown-client":
        params = _params("dcr_unknown", "http://127.0.0.1/cb")
    elif case == "no-redirect-ambiguous":
        params.pop("redirect_uri")
    r = h.client.get("/oauth/authorize?" + urlencode(params), follow_redirects=False)
    assert r.status_code == 400 and "location" not in r.headers


def test_cimd_private_target_refused_at_authorize(make_harness):
    h = make_harness(strict_cimd=True)
    url = "https://client.example/meta.json"
    h.web.serve(url, {"client_id": url, "redirect_uris": ["http://127.0.0.1/cb"]},
                ip="10.0.0.1")
    r = h.client.get("/oauth/authorize?" + urlencode(_params(url, "http://127.0.0.1/cb")))
    assert r.status_code == 400 and "could not be identified" in r.text
    assert h.web.requests == []


def test_cimd_cached_and_refreshed(make_harness):
    h = make_harness()
    flow = FLOWS[0]
    h.web.serve(flow.doc["client_id"], flow.doc)
    params = _params(flow.doc["client_id"], flow.redirect_uri)
    h.open_consent(params)
    h.open_consent(params)
    assert len(h.web.requests) == 1
    h.clock.advance(timedelta(hours=2))
    del h.web.docs[flow.doc["client_id"]]  # origin down: stale copy is still served
    h.open_consent(params)
    assert len(h.web.requests) == 2
    h.clock.advance(timedelta(days=2))
    r = h.client.get("/oauth/authorize?" + urlencode(params))
    assert r.status_code == 400


# ---------------------------------------------------------------- consent / CSRF / login
def test_cross_origin_post_rejected(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    for headers in ({}, {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
                    {"Origin": BASE, "Sec-Fetch-Site": "same-site"},
                    {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"}):
        r = h.approve(params, headers=headers)
        assert r.status_code == 403, headers


def test_csrf_cookie_required(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    _, txn = h.open_consent(_params(reg["client_id"], "http://127.0.0.1/cb"))
    h.client.cookies.clear()
    r = h.client.post("/oauth/authorize", headers=SAME_ORIGIN, data={
        "txn": txn, "password": PASSWORD, "totp": h.totp(), "preset": "full",
        "action": "approve"}, follow_redirects=False)
    assert r.status_code == 403


def test_txn_tamper_and_expiry(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    _, txn = h.open_consent(_params(reg["client_id"], "http://127.0.0.1/cb"))
    form = {"password": PASSWORD, "preset": "full", "action": "approve"}
    r = h.client.post("/oauth/authorize", headers=SAME_ORIGIN, follow_redirects=False,
                      data={**form, "txn": txn[:-3] + "AAA", "totp": h.totp()})
    assert r.status_code == 400
    h.clock.advance(timedelta(minutes=11))
    r = h.client.post("/oauth/authorize", headers=SAME_ORIGIN, follow_redirects=False,
                      data={**form, "txn": txn, "totp": h.totp()})
    assert r.status_code == 400 and "expired" in r.text


def test_wrong_factors_and_lockout(make_harness):
    h = make_harness(lockout_base_s=60)  # each h.totp() moves the clock by 31 s
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    assert h.approve(params, password="wrong password").status_code == 401
    assert h.approve(params, totp="000000").status_code == 401
    code = h.totp()
    assert h.approve(params, totp=code).status_code == 302
    assert h.approve(params, totp=code).status_code == 401  # TOTP replay (failure 1)
    for _ in range(4):
        assert h.approve(params, password="nope").status_code == 401
    r = h.approve(params)  # 5 consecutive failures → locked out, even with right factors
    assert r.status_code == 429 and "Retry-After" in r.headers
    h.clock.advance(timedelta(minutes=5))
    assert h.approve(params).status_code == 302


def test_login_rate_limit_before_hashing(make_harness):
    h = make_harness(login_per_ip_max=3, lockout_after=100)
    h.bootstrap_owner()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    params = _params(reg["client_id"], "http://127.0.0.1/cb")
    calls = 0
    orig = h.svc.owner.verify_password

    async def counting(owner, pw):
        nonlocal calls
        calls += 1
        return await orig(owner, pw)

    h.svc.owner.verify_password = counting  # type: ignore[method-assign]
    for _ in range(3):
        assert h.approve(params, password="nope").status_code == 401
    assert h.approve(params).status_code == 429
    assert calls == 3  # the throttled attempt never reached the hasher


def test_no_owner_means_no_login(make_harness):
    h = make_harness()
    h.totp_secret = "JBSWY3DPEHPK3PXP"
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    assert h.approve(_params(reg["client_id"], "http://127.0.0.1/cb")).status_code == 401


def test_deny(make_harness):
    h = make_harness()
    reg = h.register(redirect_uris=["http://127.0.0.1/cb"])
    r = h.approve(_params(reg["client_id"], "http://127.0.0.1:9/cb"), action="deny",
                  password="", totp="1")
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["access_denied"] and q["iss"] == [BASE]


# ---------------------------------------------------------------- DCR
@pytest.mark.parametrize("body", [
    {}, {"redirect_uris": []}, {"redirect_uris": ["http://app.example/cb"]},
    {"redirect_uris": ["https://app.example/cb#x"]},
    {"redirect_uris": ["https://app.example/cb"], "token_endpoint_auth_method": "private_key_jwt"},
    {"redirect_uris": ["https://app.example/cb"], "grant_types": ["client_credentials"]},
    {"redirect_uris": ["https://app.example/cb"], "response_types": ["token"]},
    ["not-an-object"]])
def test_dcr_validation(make_harness, body):
    h = make_harness()
    r = h.client.post("/oauth/register", json=body)
    assert r.status_code == 400 and r.json()["error"].startswith("invalid_")


def test_dcr_response_shape(make_harness):
    h = make_harness()
    out = h.register(client_name="Bad\x00Name<script>", redirect_uris=[CLAUDE_WEB_CALLBACK],
                     token_endpoint_auth_method="client_secret_post")
    assert out["client_id"].startswith("dcr_") and out["client_secret"]
    assert out["client_secret_expires_at"] == 0 and "client_secret_sha256" not in out
    assert out["client_name"] == "BadName<script>"
    r = h.client.post("/oauth/register", content=b"{nope", headers={"content-type":
                                                                    "application/json"})
    assert r.status_code == 400


def test_dcr_rate_limit(make_harness):
    h = make_harness()
    for _ in range(10):
        h.register(redirect_uris=["http://127.0.0.1/cb"])
    r = h.client.post("/oauth/register", json={"redirect_uris": ["http://127.0.0.1/cb"]})
    assert r.status_code == 429
    h.clock.advance(timedelta(hours=1, seconds=1))
    h.register(redirect_uris=["http://127.0.0.1/cb"])


def test_dcr_gc(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    unused = h.register(redirect_uris=["http://127.0.0.1/cb"])
    used_id, _, _ = full_grant(h, FLOWS[3])
    h.clock.advance(timedelta(hours=25))
    h.register(redirect_uris=["http://127.0.0.1/cb"])  # registration triggers GC
    r = h.client.get("/oauth/authorize?" + urlencode(_params(unused["client_id"],
                                                             "http://127.0.0.1/cb")))
    assert r.status_code == 400
    assert h.call(h.svc.clients.get, used_id) is not None


# ---------------------------------------------------------------- revoke
def test_revoke_endpoint(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _, tok = full_grant(h)
    other = h.register(redirect_uris=["http://127.0.0.1/cb"])
    r = h.client.post("/oauth/revoke", data={"client_id": other["client_id"],
                                             "token": tok["refresh_token"]})
    assert r.status_code == 200
    assert h.whoami(tok["access_token"]).status_code == 200  # other client: no effect
    assert h.client.post("/oauth/revoke", data={"client_id": client_id, "token": "junk"}
                         ).status_code == 200
    r = h.client.post("/oauth/revoke", data={"client_id": client_id,
                                             "token": tok["refresh_token"]})
    assert r.status_code == 200
    assert h.whoami(tok["access_token"]).status_code == 401
    assert h.token(grant_type="refresh_token", client_id=client_id,
                   refresh_token=tok["refresh_token"]).json()["error"] == "invalid_grant"
    assert h.client.post("/oauth/revoke", data={"token": "x"}).status_code == 401


def test_revoke_access_only(make_harness):
    h = make_harness()
    h.bootstrap_owner()
    client_id, _, tok = full_grant(h)
    h.client.post("/oauth/revoke", data={"client_id": client_id, "token": tok["access_token"]})
    assert h.whoami(tok["access_token"]).status_code == 401
    r = h.token(grant_type="refresh_token", client_id=client_id,
                refresh_token=tok["refresh_token"])
    assert r.status_code == 200


def test_basic_client_auth_fallback(make_harness):
    import base64

    h = make_harness()
    h.bootstrap_owner()
    flow = FLOWS[1]  # confidential DCR client
    client_id, secret = setup_client(h, flow)
    code, verifier = h.authorize(client_id, flow.redirect_uri)
    basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    r = h.client.post("/oauth/token", headers={"Authorization": f"Basic {basic}"}, data={
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "redirect_uri": flow.redirect_uri})
    assert r.status_code == 200, r.text
    bad = base64.b64encode(f"{client_id}:wrong".encode()).decode()
    r = h.client.post("/oauth/token", headers={"Authorization": f"Basic {bad}"},
                      data={"grant_type": "refresh_token",
                            "refresh_token": r.json()["refresh_token"]})
    assert r.status_code == 401
