"""Guest sign-in (WS-Auth, ADR 0088 #5, #14): one-time code typed in the starting browser,
guest tokens bound to the link, owner endpoints refuse guest tokens."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from selfmcp_core.contracts.spaces import LinkPerms, ShareLink
from selfmcp_core.testing.m7_fakes import FakeLoginMailer
from selfmcp_server.auth.guest import (
    GuestAuth,
    GuestAuthError,
    LoginRefused,
    MemoryGuestStore,
    valid_redirect,
)
from selfmcp_server.mcp_front.testing import client

from .conftest import GuestStack, share

pytestmark = pytest.mark.m7

REDIRECT = "http://127.0.0.1:33418/callback"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class _Key:
    """ServerKey-like signer for unit tests (HMAC over JSON)."""

    def __init__(self) -> None:
        from selfmcp_server.auth.crypto import ServerKey

        self.k = ServerKey.__new__(ServerKey)
        self.k._key = secrets.token_bytes(32)

    def sign(self, payload: dict[str, Any]) -> str:
        return self.k.sign(payload)

    def unsign(self, blob: str) -> dict[str, Any] | None:
        return self.k.unsign(blob)


class _Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 4, 12, tzinfo=UTC)

    def now(self) -> datetime:
        return self.t


def _link(*, login: bool = True, allowed: tuple[str, ...] = (),
          expires: timedelta = timedelta(days=30)) -> ShareLink:
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    return ShareLink(uuid.uuid4(), uuid.uuid4(), "Partner", LinkPerms(notes="write"), login,
                     now, now + expires, allowed_emails=allowed)


def _auth(**kw: Any) -> tuple[GuestAuth, FakeLoginMailer, _Clock]:
    mailer = FakeLoginMailer()
    clock = _Clock()
    return GuestAuth(MemoryGuestStore(), key=_Key(), log_key=b"k" * 32, mailer=mailer,
                     clock=clock, https=True, **kw), mailer, clock  # type: ignore[arg-type]


async def _flow(auth: GuestAuth, link: ShareLink, mailer: FakeLoginMailer,
                email: str = "guest@example.org") -> tuple[str, str, str, str]:
    """(txn, flow id, code, browser nonce) after the code mail."""
    cid = auth.register_client(link, {"redirect_uris": [REDIRECT]})["client_id"]
    _, challenge = _pkce()
    browser = "browser-nonce-1"
    txn = auth.begin(link, {"client_id": cid, "redirect_uri": REDIRECT,
                            "response_type": "code", "code_challenge": challenge,
                            "code_challenge_method": "S256", "state": "st1"}, browser)
    flow = await auth.send_code(link, txn, email, browser, "198.51.100.7",
                                space_title="Project X")
    m = re.search(r"Code: (\d{8})", mailer.sent[-1][2]) if mailer.sent else None
    return txn, str(flow), m.group(1) if m else "", browser


async def test_code_only_completes_in_the_starting_browser() -> None:
    auth, mailer, _ = _auth()
    link = _link()
    txn, flow, code, browser = await _flow(auth, link, mailer)
    _subject, body = mailer.sent[-1][1:]
    assert "http" not in body and "Project X" in body  # nothing to click (G24)
    with pytest.raises(LoginRefused):
        await auth.check_code(link, txn, flow, code, "other-browser",
                              email="guest@example.org")
    target = await auth.check_code(link, txn, flow, code, browser, email="guest@example.org")
    q = parse_qs(urlsplit(target).query)
    assert q["state"] == ["st1"] and q["code"]
    with pytest.raises(LoginRefused):  # single use
        await auth.check_code(link, txn, flow, code, browser, email="guest@example.org")


async def test_wrong_codes_lock_the_flow_and_expire() -> None:
    auth, mailer, clock = _auth()
    link = _link()
    txn, flow, code, browser = await _flow(auth, link, mailer)
    for _ in range(5):
        with pytest.raises(LoginRefused):
            await auth.check_code(link, txn, flow, "00000000" if code != "00000000"
                                  else "11111111", browser, email="guest@example.org")
    with pytest.raises(LoginRefused):  # attempts used up, even with the right code
        await auth.check_code(link, txn, flow, code, browser, email="guest@example.org")
    txn, flow, code, browser = await _flow(auth, link, mailer)
    clock.t += timedelta(minutes=11)
    with pytest.raises(LoginRefused):
        await auth.check_code(link, txn, flow, code, browser, email="guest@example.org")


async def test_allow_list_is_not_an_oracle_and_limits_hold() -> None:
    auth, mailer, _ = _auth()
    link = _link(allowed=("@example.org",))
    await _flow(auth, link, mailer, "someone@elsewhere.test")
    assert mailer.sent == []  # no mail, but the same next page
    for _ in range(3):
        await _flow(auth, link, mailer, "a@example.org")
    with pytest.raises(LoginRefused) as exc:
        await _flow(auth, link, mailer, "a@example.org")  # per address 3/h
    assert exc.value.status == 429
    events = auth.store.events  # type: ignore[attr-defined]
    assert all("example.org" not in e[3] for e in events)  # digests only (G21)


async def test_tokens_bound_to_link_expiry_and_refresh_reuse() -> None:
    auth, mailer, clock = _auth()
    link = _link(expires=timedelta(minutes=30))
    cid = auth.register_client(link, {"redirect_uris": [REDIRECT]})["client_id"]
    verifier, challenge = _pkce()
    browser = "b"
    txn = auth.begin(link, {"client_id": cid, "redirect_uri": REDIRECT,
                            "response_type": "code", "code_challenge": challenge,
                            "code_challenge_method": "S256"}, browser)
    flow = await auth.send_code(link, txn, "g@example.org", browser, None,
                                space_title="X", display_name="Alex")
    code = re.search(r"Code: (\d{8})", mailer.sent[-1][2]).group(1)  # type: ignore[union-attr]
    target = await auth.check_code(link, txn, str(flow), code, browser,
                                   email="g@example.org", display_name="Alex")
    auth_code = parse_qs(urlsplit(target).query)["code"][0]
    with pytest.raises(GuestAuthError):  # PKCE
        await auth.token(link, {"grant_type": "authorization_code", "code": auth_code,
                                "code_verifier": "x" * 50, "redirect_uri": REDIRECT})
    tok = await auth.token(link, {"grant_type": "authorization_code", "code": auth_code,
                                  "code_verifier": verifier, "redirect_uri": REDIRECT,
                                  "client_id": cid})
    assert tok["access_token"].startswith("smcp_gat_") and tok["expires_in"] <= 1800
    with pytest.raises(GuestAuthError):  # the code is single use
        await auth.token(link, {"grant_type": "authorization_code", "code": auth_code,
                                "code_verifier": verifier})
    p = await auth.principal_for(link, f"Bearer {tok['access_token']}")
    assert p is not None and p.is_guest and p.link_id == link.id
    assert p.client_label == "Alex"
    other = _link()
    assert await auth.principal_for(other, f"Bearer {tok['access_token']}") is None
    new = await auth.token(link, {"grant_type": "refresh_token",
                                  "refresh_token": tok["refresh_token"]})
    with pytest.raises(GuestAuthError):  # reuse of the rotated refresh token
        await auth.token(link, {"grant_type": "refresh_token",
                                "refresh_token": tok["refresh_token"]})
    assert await auth.principal_for(link, f"Bearer {new['access_token']}") is None
    clock.t += timedelta(minutes=31)
    assert await auth.principal_for(link, f"Bearer {tok['access_token']}") is None


async def test_owner_credentials_never_authenticate_a_guest() -> None:
    auth, _, _ = _auth()
    link = _link(login=True)
    for header in (None, "Bearer smcp_st_" + "a" * 40, "Bearer smcp_at_" + "b" * 40,
                   "Basic eDp5", "Bearer smcp_gat_" + "c" * 40):
        assert await auth.principal_for(link, header) is None
    anon = _link(login=False)
    p1 = await auth.principal_for(anon, "Bearer smcp_st_" + "a" * 40)
    p2 = await auth.principal_for(anon, None)
    assert p1 is not None and p1 == p2 and p1.is_guest and p1.client_label == "Partner"


def test_redirects_and_client_binding() -> None:
    assert valid_redirect("https://claude.ai/api/mcp/auth_callback")
    assert valid_redirect("http://127.0.0.1:5555/cb")
    for bad in ("http://example.org/cb", "https://u:p@example.org/", "javascript:alert(1)",
                "https://example.org/#frag"):
        assert not valid_redirect(bad)
    auth, _, _ = _auth()
    a, b = _link(), _link()
    cid = auth.register_client(a, {"redirect_uris": [REDIRECT]})["client_id"]
    assert auth.client_redirects(a, cid) == [REDIRECT]
    assert auth.client_redirects(b, cid) is None  # a client of another link


def test_sign_in_pages_name_who_gets_the_access() -> None:
    """G24: a forwarded authorize URL of someone else's client is visible as such."""
    from selfmcp_server.auth.guest import code_page, destination, email_page

    assert destination("https://attacker.example/cb") == "attacker.example"
    assert destination("http://127.0.0.1:5555/cb") == "an app on this computer"
    assert destination("") == "an unknown app"
    for resp in (email_page("Project X", "t", https=True,
                            redirect_uri="https://attacker.example/cb"),
                 code_page("t", "f", "a@example.org", "", https=True,
                           target="https://attacker.example/cb")):
        body = bytes(resp.body).decode()
        assert "Access goes to: attacker.example" in body
        assert "If someone sent you this page, close it." in body
    body = bytes(email_page("P", "t", https=True,
                            redirect_uri="https://<b>x</b>.example/").body).decode()
    assert "<b>x</b>" not in body  # escaped


async def test_full_sign_in_over_http_with_the_local_mail_server(gstack: GuestStack) -> None:
    _space, token, _ = await share(gstack, login=True)
    base = gstack.base
    url = f"{base}/s/{token}"
    async with httpx.AsyncClient(follow_redirects=False) as http:
        r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            headers={"Accept": "application/json, text/event-stream"})
        assert r.status_code == 401
        meta_url = re.search(r'resource_metadata="([^"]+)"',
                             r.headers["www-authenticate"]).group(1)  # type: ignore[union-attr]
        local = meta_url.replace("http://127.0.0.1:8765", base)
        prm = (await http.get(local)).json()
        issuer = prm["authorization_servers"][0].replace("http://127.0.0.1:8765", base)
        asm = (await http.get(f"{base}/.well-known/oauth-authorization-server"
                              f"{urlsplit(issuer).path}")).json()
        reg = (await http.post(asm["registration_endpoint"].replace(
            "http://127.0.0.1:8765", base), json={"redirect_uris": [REDIRECT]})).json()
        verifier, challenge = _pkce()
        authz = asm["authorization_endpoint"].replace("http://127.0.0.1:8765", base)
        r = await http.get(authz, params={
            "client_id": reg["client_id"], "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s9",
            "resource": prm["resource"]})
        assert r.status_code == 200 and r.headers["referrer-policy"] == "no-referrer"
        assert "Access goes to: an app on this computer" in r.text  # G24: loopback client
        txn = re.search(r'name="txn" value="([^"]+)"', r.text).group(1)  # type: ignore[union-attr]
        cookie = r.headers["set-cookie"].split(";")[0]
        r = await http.post(authz, data={"txn": txn, "step": "email",
                                         "email": "guest@example.org", "name": "Dana"},
                            headers={"Cookie": cookie})
        assert r.status_code == 200, r.text
        assert "Access goes to: an app on this computer" in r.text
        flow = re.search(r'name="flow" value="([^"]+)"', r.text).group(1)  # type: ignore[union-attr]
        code = gstack.sink.last_code()
        # the code typed in another browser completes nothing
        r = await http.post(authz, data={"txn": txn, "step": "code", "flow": flow,
                                         "code": code, "email": "guest@example.org"},
                            headers={"Cookie": "selfmcp-guest-login=someone-else"})
        assert r.status_code == 403
        r = await http.post(authz, data={"txn": txn, "step": "code", "flow": flow,
                                         "code": code, "email": "guest@example.org",
                                         "name": "Dana"}, headers={"Cookie": cookie})
        assert r.status_code == 303
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert q["state"] == ["s9"]
        tok = (await http.post(asm["token_endpoint"].replace("http://127.0.0.1:8765", base),
                               data={"grant_type": "authorization_code", "code": q["code"][0],
                                     "code_verifier": verifier, "redirect_uri": REDIRECT,
                                     "client_id": reg["client_id"]})).json()
        # owner endpoints refuse the guest token (G7, IMP-10)
        r = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1,
                                                 "method": "tools/list"},
                            headers={"Authorization": f"Bearer {tok['access_token']}"})
        assert r.status_code in (401, 403, 404)
        # owner AS refuses a guest resource (G9)
        r = await http.get(f"{base}/oauth/authorize", params={"resource": url})
        assert r.status_code in (400, 404)
    async with client(url, tok["access_token"]) as c:
        r = await c.call_tool("space_overview", {})
        text = "".join(getattr(b, "text", "") for b in r.content)
        assert text.startswith('You are talking to GUEST "Dana" (link "Partner")')
        r = await c.call_tool("thread_post", {"text": "hello from Dana"})
        assert not r.is_error, r.content
    joined = "\n".join(gstack.logs)
    assert token not in joined and code not in joined and "guest@example.org" not in joined
