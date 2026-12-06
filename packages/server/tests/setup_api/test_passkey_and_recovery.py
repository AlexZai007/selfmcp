"""Passkeys added from the installer's link and a new recovery phrase (ADR 0108)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any

import cbor2
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from selfmcp_core.contracts.vault import VaultBadCredentials
from selfmcp_core.settings import Settings
from selfmcp_server.app import create_app
from selfmcp_server.setup_api import get_service

PASSWORD = "correct horse battery staple"
URL = "http://localhost:8000"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def new_credential(options: dict[str, Any], *, origin: str = URL) -> dict[str, Any]:
    """What a browser's ``navigator.credentials.create`` returns, made in software."""
    key = ec.generate_private_key(ec.SECP256R1())
    cid = secrets.token_bytes(16)
    pub = key.public_key().public_numbers()
    cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: pub.x.to_bytes(32, "big"),
                        -3: pub.y.to_bytes(32, "big")})
    auth = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([0x45])
            + (0).to_bytes(4, "big") + bytes(16) + len(cid).to_bytes(2, "big") + cid + cose)
    cdj = json.dumps({"type": "webauthn.create", "challenge": options["challenge"],
                      "origin": origin, "crossOrigin": False}).encode()
    att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
    return {"id": b64u(cid), "rawId": b64u(cid), "type": "public-key",
            "response": {"clientDataJSON": b64u(cdj), "attestationObject": b64u(att),
                         "transports": ["internal"]}, "clientExtensionResults": {}}


@pytest.fixture
def h(settings: Settings, vault24: Any) -> Any:
    app = create_app(settings.model_copy(update={"public_url": URL}))
    with TestClient(app, base_url=URL) as client:
        svc = get_service(app.state.ctx)
        svc.deps.refresh()
        svc.deps.vault = vault24
        svc.deps.passkeys._vault = lambda: vault24  # one vault for the module and the API
        token = svc.tokens.issue()
        hd = {"Authorization": f"Bearer {token}"}
        r = client.post("/setup/api/owner", json={"password": PASSWORD}, headers=hd)
        assert r.status_code == 200, r.text
        yield client, svc, hd, vault24


def link(client: TestClient, hd: dict[str, str], device: str = "laptop") -> str:
    r = client.post("/setup/api/passkey-link", json={"device": device}, headers=hd)
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith(f"{URL}/setup/passkey/")
    return url[len(URL):]


def open_page(client: TestClient, path: str) -> tuple[Any, dict[str, Any]]:
    r = client.get(path)
    assert r.status_code == 200, r.text
    m = re.search(r'<script type="application/json" id="d">(.*?)</script>', r.text, re.S)
    assert m
    return r, json.loads(m.group(1))


SAME = {"Origin": URL, "Sec-Fetch-Site": "same-origin"}


def test_passkey_link_page_adds_a_pinned_passkey_once(h: Any) -> None:
    client, _svc, hd, vault = h
    path = link(client, hd)
    page, data = open_page(client, path)
    assert "Add a passkey on this computer" in page.text and "Owner password" in page.text
    csp = page.headers["content-security-policy"]
    assert "script-src 'nonce-" in csp and "frame-ancestors 'none'" in csp
    assert page.headers["cache-control"] == "no-store"
    opts = data["options"]
    assert opts["authenticatorSelection"]["authenticatorAttachment"] == "platform"
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    body = {"credential": new_credential(opts), "state": data["state"],
            "password": PASSWORD, "label": "MacBook"}
    # another site cannot post it
    assert client.post(path, json=body, headers={"Origin": "https://evil.example",
                                                 "Sec-Fetch-Site": "cross-site"}
                       ).status_code == 403
    wrong = client.post(path, json={**body, "password": "not the password"}, headers=SAME)
    assert wrong.status_code == 403 and "password is wrong" in wrong.json()["error"]
    assert not vault.state.passkeys
    # the device already made the passkey: the retry sends the signed pending one, not a
    # second credential (the ceremony's challenge is spent)
    assert client.post(path, json=body, headers=SAME).status_code == 400
    retry = {"pending": wrong.json()["pending"], "password": PASSWORD, "label": "MacBook"}
    ok = client.post(path, json=retry, headers=SAME)
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"ok": True, "label": "MacBook", "passkeys": 1}
    assert len(vault.state.passkeys) == 1
    st = client.get("/setup/api/status", headers=hd).json()
    assert st["passkeys"] == 1
    # the link is used up
    assert client.get(path).status_code == 404
    assert client.post(path, json=body, headers=SAME).status_code == 404


def test_phone_link_asks_for_a_phone_and_links_expire(h: Any) -> None:
    client, svc, hd, _ = h
    path = link(client, hd, "phone")
    page, data = open_page(client, path)
    assert "Add a passkey on your phone" in page.text and "Use a phone or tablet" in page.text
    assert data["options"]["authenticatorSelection"]["authenticatorAttachment"] == \
        "cross-platform"
    assert data["options"]["hints"] == ["hybrid"]
    assert client.post("/setup/api/passkey-link", json={"device": "toaster"},
                       headers=hd).status_code == 400
    assert client.get("/setup/passkey/not-a-link").status_code == 404
    from datetime import timedelta

    later = svc.clock.now() + timedelta(minutes=31)
    svc.clock = type("C", (), {"now": staticmethod(lambda: later)})()
    r = client.get(path)
    assert r.status_code == 404 and "expired" in r.text


def test_recovery_phrase_is_replaced_and_the_old_one_stops_working(h: Any) -> None:
    client, _svc, hd, vault = h
    old = vault.state.recovery
    r = client.post("/setup/api/recovery/rotate", json={"password": PASSWORD}, headers=hd)
    assert r.status_code == 200, r.text
    new = r.json()["recovery_phrase"]
    assert len(new.split()) == 24 and new != old and vault.state.recovery == new
    import asyncio

    with pytest.raises(VaultBadCredentials):
        asyncio.run(vault.unlock(recovery_phrase=old))
    assert client.post("/setup/api/recovery/rotate", json={"password": "wrong one here"},
                       headers=hd).status_code == 403


def test_advanced_mode_needs_the_vault_password_to_rotate(settings: Settings,
                                                          vault24: Any) -> None:
    app = create_app(settings.model_copy(update={"public_url": URL}))
    with TestClient(app, base_url=URL) as client:
        svc = get_service(app.state.ctx)
        svc.deps.refresh()
        svc.deps.vault = vault24
        hd = {"Authorization": f"Bearer {svc.tokens.issue()}"}
        vp = "a separate vault password"
        assert client.post("/setup/api/owner", json={"password": PASSWORD,
                                                     "vault_password": vp},
                           headers=hd).status_code == 200
        r = client.post("/setup/api/recovery/rotate", json={"password": PASSWORD}, headers=hd)
        assert r.status_code == 400 and "vault password" in r.json()["error"]
        r = client.post("/setup/api/recovery/rotate", json={"password": PASSWORD,
                                                            "vault_password": "wrong one"},
                        headers=hd)
        assert r.status_code == 403
        r = client.post("/setup/api/recovery/rotate", json={"password": PASSWORD,
                                                            "vault_password": vp}, headers=hd)
        assert r.status_code == 200 and len(r.json()["recovery_phrase"].split()) == 24
