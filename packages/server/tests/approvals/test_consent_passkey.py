"""The MCP sign-in page offers the owner's passkey first (ADR 0108)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from .conftest import BASE, SAME_ORIGIN, SoftPasskey

pytestmark = [pytest.mark.m3, pytest.mark.approvals]
REDIRECT = "http://127.0.0.1:5555/cb"


def open_consent(h: Any) -> Any:
    reg = h.client.post("/oauth/register", json={
        "client_name": "Test app", "redirect_uris": [REDIRECT],
        "token_endpoint_auth_method": "none"})
    assert reg.status_code == 201, reg.text
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return h.client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": reg.json()["client_id"],
        "redirect_uri": REDIRECT, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": "s1", "resource": f"{BASE}/mcp"})


def page_bits(r: Any) -> tuple[str, dict[str, Any] | None]:
    txn = re.search(r'name="txn" value="([^"]+)"', r.text)
    assert txn, r.text
    m = re.search(r'<script type="application/json" id="pkd">(.*?)</script>', r.text, re.S)
    return txn.group(1), json.loads(m.group(1)) if m else None


def approve(h: Any, txn: str, **form: str) -> Any:
    data = {"txn": txn, "preset": "read-only", "mode": "compact", "label": "", **form}
    return h.client.post("/oauth/authorize", data=data, headers=SAME_ORIGIN,
                         follow_redirects=False)


def test_without_a_passkey_the_page_asks_for_password_and_code(h: Any) -> None:
    r = open_consent(h)
    assert r.status_code == 200
    _, offer = page_bits(r)
    assert offer is None and "Approve with passkey" not in r.text
    assert 'type="password"' in r.text and "script-src" not in \
        r.headers["content-security-policy"]


def test_passkey_signs_in_and_issues_the_code(h: Any) -> None:
    key = h.enroll()
    r = open_consent(h)
    txn, offer = page_bits(r)
    assert offer is not None and "Approve with passkey" in r.text
    assert "wants to connect to your" in r.text and "Cancel" in r.text
    nonce = re.search(r'<script nonce="([^"]+)">', r.text)
    assert nonce and f"'nonce-{nonce.group(1)}'" in r.headers["content-security-policy"]
    cred = key.get(offer["publicKey"])
    csrf = h.client.cookies.get("selfmcp_csrf")
    done = approve(h, txn, action="approve", pk_credential=json.dumps(cred),
                   pk_state=offer["state"])
    assert done.status_code == 302, done.text
    assert parse_qs(urlsplit(done.headers["location"]).query)["code"]
    # the same assertion cannot sign in twice, even with the page's cookie put back
    h.client.cookies.set("selfmcp_csrf", csrf)
    again = approve(h, txn, action="approve", pk_credential=json.dumps(cred),
                    pk_state=offer["state"])
    assert again.status_code == 401 and "passkey did not work" in again.text


def test_a_foreign_passkey_is_refused_and_the_password_still_works(h: Any) -> None:
    h.enroll()
    r = open_consent(h)
    txn, offer = page_bits(r)
    assert offer is not None
    stranger = SoftPasskey()
    bad = approve(h, txn, action="approve", pk_state=offer["state"],
                  pk_credential=json.dumps(stranger.get({"challenge": offer["publicKey"][
                      "challenge"]})))
    assert bad.status_code == 401 and 'role="alert"' in bad.text
    from .conftest import OWNER_WORDS

    ok = approve(h, txn, action="approve", password=OWNER_WORDS, totp=h.totp())
    assert ok.status_code == 302, ok.text
