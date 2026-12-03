"""Passkey sign-in ``/i/login`` and panel sessions (ARCH §5.4, §6.3)."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.approvals import (
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    challenge_digest,
)
from selfmcp_core.testing.fakes import FakeVault

pytestmark = [pytest.mark.m3, pytest.mark.approvals]
SAME = {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"}


def open_login(h: Any) -> dict[str, Any]:
    r = h.client.get("/i/login")
    assert r.status_code == 200
    m = re.search(r'<script type="application/json" id="d">(.*?)</script>', r.text, re.S)
    assert m, r.text
    data: dict[str, Any] = json.loads(m.group(1))
    return data


def sign_in(h: Any, key: Any, page: dict[str, Any] | None = None, **kw: Any) -> Any:
    page = page or open_login(h)
    return h.client.post("/i/login", headers=SAME, json={
        "challenge": page["challenge"], "csrf": page["csrf"],
        "credential": key.get(page["publicKey"], **kw)})


def test_sessions_contract(h: Any) -> None:
    s = h.mod.sessions
    value, sess = h.call(s.create, h.owner_id, "password+totp", ip="192.0.2.1",
                         user_agent="x" * 500)
    now = h.clock.now()
    assert sess.live(now) and not sess.fresh(now) and not sess.strong
    assert len(sess.user_agent) == 200 and value not in repr(sess)
    got = h.call(s.get, value)
    assert got.id_hash == sess.id_hash and got.owner_id == h.owner_id
    assert h.call(s.get, value + "x") is None and h.call(s.get, "") is None
    assert h.call(s.mark_fresh, value).fresh(h.clock.now())
    h.clock.advance(timedelta(minutes=6))
    assert not h.call(s.get, value).fresh(h.clock.now())
    other, strong = h.call(s.create, h.owner_id, "passkey")
    assert strong.strong and strong.fresh(h.clock.now())
    h.call(s.revoke, value)
    assert h.call(s.get, value) is None and h.call(s.mark_fresh, value) is None
    assert h.call(s.revoke_all, h.owner_id) == 1 and h.call(s.get, other) is None
    late, _ = h.call(s.create, h.owner_id, "passkey")
    h.clock.advance(timedelta(hours=12, seconds=1))
    assert h.call(s.get, late) is None


def test_passkey_sign_in_creates_a_strong_session(h: Any) -> None:
    r = h.client.get("/i/login")
    assert "No passkey is registered" in r.text and 'type="password"' not in r.text
    key = h.enroll()
    page = open_login(h)
    assert "extensions" not in page["publicKey"]  # no vault: no PRF request
    r = sign_in(h, key, page)
    assert r.status_code == 200 and r.json()["next"] == "/panel/"
    cookie = r.headers["set-cookie"]
    assert "selfmcp_panel=" in cookie and "HttpOnly" in cookie
    value = h.client.cookies.get("selfmcp_panel")
    sess = h.call(h.mod.sessions.get, value)
    assert sess.strong and sess.fresh(h.clock.now()) and sess.method == "passkey"
    # the same assertion again: the ceremony is single use
    h.client.cookies.set("selfmcp_signin", "x")
    assert h.client.post("/i/login", headers=SAME, json={
        "challenge": page["challenge"], "csrf": page["csrf"],
        "credential": key.get(page["publicKey"])}).status_code == 403


def test_sign_in_refusals(h: Any, soft: Any) -> None:
    key = h.enroll()
    page = open_login(h)
    body = {"challenge": page["challenge"], "csrf": page["csrf"],
            "credential": key.get(page["publicKey"])}
    assert h.client.post("/i/login", json=body).status_code == 403  # no Origin
    assert h.client.post("/i/login", json=body, headers={
        "Origin": "https://evil.example.test", "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert h.client.post("/i/login", json={**body, "csrf": ""}, headers=SAME).status_code == 403
    assert h.client.post("/i/login", json={"challenge": page["challenge"], "csrf": page["csrf"]},
                         headers=SAME).status_code == 400
    assert sign_in(h, key, page, uv=False).status_code == 403
    stranger = soft()
    assert h.client.post("/i/login", headers=SAME, json={
        **body, "credential": stranger.get({**page["publicKey"], "allowCredentials": []})
    }).status_code == 403
    assert h.client.cookies.get("selfmcp_panel") is None


class WebAuthnVault(FakeVault):
    """``FakeVault`` that checks approvals the way vaultd does: a real WebAuthn assertion
    by a pinned key, over a nonce it issued for exactly this action and target."""

    def _approval(self, token: ApprovalToken | None, action: str,
                  target: ApprovalTarget) -> None:
        import webauthn

        s = self.state
        if token is None or token.proof is None or s.issued.pop(token.nonce, None) != (
                action, target):
            raise ApprovalRejected("approval rejected")
        cred = dict(token.proof.credential)  # type: ignore[union-attr]
        try:
            webauthn.verify_authentication_response(
                credential=cred, expected_rp_id="localhost",
                expected_origin="http://localhost",
                expected_challenge=challenge_digest(action, target, token.nonce),
                credential_public_key=s.passkeys[cred["id"]][0],
                credential_current_sign_count=0, require_user_verification=True)
        except Exception as exc:
            raise ApprovalRejected("approval rejected") from exc


def test_sign_in_unlocks_and_enrolls_with_prf(make_harness: Any, soft: Any) -> None:
    vault = WebAuthnVault.unlocked()
    h = make_harness(vault=lambda: vault)
    key = h.enroll(soft(prf=True), password=vault.state.password)
    other = h.enroll(soft(prf=True), password=vault.state.password)
    page = open_login(h)
    assert key.id in page["publicKey"]["extensions"]["prf"]["evalByCredential"]
    # the page's challenge is vaultd's ``passkey.prf`` challenge for the first key without
    # a wrap; a different key signing it is signed in and nothing more (ADR 0048 #1)
    assert sign_in(h, other, page).json()["vault"] == "none"
    assert not any(p.prf for p in h.call(vault.passkey_list))
    page = open_login(h)
    assert sign_in(h, key, page).json()["vault"] == "enrolled"  # vault open: enroll
    assert [p.prf for p in h.call(vault.passkey_list)
            if p.credential_id == key.id] == [True]
    # nothing in the app can enrol without the owner's proof
    with pytest.raises(Exception, match=r"password|approval"):
        h.call(vault.prf_enroll, other.id, b"p" * 32)
    assert sign_in(h, other).json()["vault"] == "enrolled"  # its turn now
    assert sign_in(h, key).json()["vault"] == "none"  # nothing left to do
    h.call(vault.lock)
    r = sign_in(h, key)
    assert r.json()["vault"] == "unlocked" and not h.call(vault.status).locked
    h.call(vault.lock)
    vault.state.available = False  # vaultd down: sign-in still works
    r = sign_in(h, key)
    assert r.status_code == 200 and r.json()["vault"] == "none"
    # ... but a key vaultd could not confirm gets no window for dangerous actions
    sess = h.call(h.mod.sessions.get, h.client.cookies.get("selfmcp_panel"))
    assert sess is not None and not sess.fresh(h.clock.now())


def test_a_key_vaultd_never_pinned_cannot_sign_in(make_harness: Any, soft: Any) -> None:
    """A row put into the ``passkey`` table behind the app's back (ADR 0045 #9)."""
    vault = FakeVault.unlocked()
    h = make_harness(vault=lambda: vault)
    pinned = h.enroll(soft(), password=vault.state.password)
    h.mod.passkeys._vault = lambda: None  # the app's table gets a row, vaultd no pin
    planted = h.enroll(soft())
    h.mod.passkeys._vault = lambda: vault
    r = sign_in(h, planted)
    assert r.status_code == 403 and h.client.cookies.get("selfmcp_panel") is None
    r = sign_in(h, pinned)
    assert r.status_code == 200
    sess = h.call(h.mod.sessions.get, h.client.cookies.get("selfmcp_panel"))
    assert sess.fresh(h.clock.now())
