"""``HttpOwnerSetup``: bearer setup token from memory, one refetch on 401, plain errors,
https only off this computer, passkey links only to the server's own origin."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from wizard_fakes import WORDS, fake_secret

from selfmcp_installer.wizard.owner_api import HttpOwnerSetup, OwnerSetupError

pytestmark = pytest.mark.m5
BASE = "https://hub.example.test/mcp"


class Server:
    def __init__(self) -> None:
        self.tokens = [fake_secret("t", 30), fake_secret("u", 30)]
        self.valid = self.tokens[0]
        self.seen: list[tuple[str, str, Any]] = []
        self.passkey_url = "https://hub.example.test/setup/passkey/abc"

    def handler(self, rq: httpx.Request) -> httpx.Response:
        body = json.loads(rq.content) if rq.content else None
        self.seen.append((rq.method, rq.url.path, body))
        if rq.headers.get("authorization") != f"Bearer {self.valid}":
            return httpx.Response(401, json={"error": "bad token"})
        p = rq.url.path
        if p == "/setup/api/status":
            return httpx.Response(200, json={"owner_exists": True, "passkeys": 2,
                                             "totp": True, "statistics": None,
                                             "backup": "none", "password_kind": "simple"})
        if p == "/setup/api/owner":
            if len(body["password"]) < 12:
                return httpx.Response(400, json={"error": "password too short"})
            return httpx.Response(200, json={"recovery_phrase": " ".join(WORDS)})
        if p == "/setup/api/passkey-link":
            return httpx.Response(200, json={"url": self.passkey_url})
        if p == "/setup/api/totp":
            return httpx.Response(200, json={"secret": "JBSW", "uri": "otpauth://totp/x"})
        if p == "/setup/api/totp/confirm":
            return httpx.Response(200, json={"ok": True, "recovery_codes": ["a1", "b2"]})
        if p == "/setup/api/backup":
            return httpx.Response(200, json={"ok": True, "restic_password": "rp"})
        if p == "/setup/api/recovery/rotate":
            return httpx.Response(200, json={"recovery_phrase": "too short"})
        return httpx.Response(200, json={})


def make(server: Server, url: str = BASE) -> tuple[HttpOwnerSetup, list[int]]:
    fetched: list[int] = []

    async def token() -> SecretStr:
        fetched.append(1)
        return SecretStr(server.tokens[(len(fetched) - 1) % len(server.tokens)])

    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    return HttpOwnerSetup(url, token, client=client), fetched


async def test_calls_and_parsing() -> None:
    srv = Server()
    api, _ = make(srv)
    st = await api.status()
    assert st.owner_exists and st.passkeys == 2 and st.backup == "none"
    ph = await api.create_owner(SecretStr("long-enough-password"), None)
    assert ph.split() == list(WORDS)
    assert await api.passkey_link("phone") == srv.passkey_url
    t = await api.totp_begin()
    assert t.uri.get_secret_value().startswith("otpauth://")
    got = await api.totp_confirm("123456")
    assert got.ok and [c.get_secret_value() for c in got.recovery_codes] == ["a1", "b2"]
    await api.set_statistics(True)
    b = await api.set_backup("s3", {"bucket": "b"}, {"secret_access_key": SecretStr("k")})
    assert b.ok and b.restic_password is not None
    sent = {p: body for _, p, body in srv.seen}
    assert sent["/setup/api/backup"]["secrets"] == {"secret_access_key": "k"}
    assert sent["/setup/api/statistics"] == {"enabled": True}


async def test_server_error_is_plain() -> None:
    api, _ = make(Server())
    with pytest.raises(OwnerSetupError, match="password too short"):
        await api.create_owner(SecretStr("short"), None)
    with pytest.raises(OwnerSetupError, match="24-word"):
        await api.rotate_recovery(SecretStr("x"))


async def test_expired_token_is_fetched_again_once() -> None:
    srv = Server()
    api, fetched = make(srv)
    await api.status()
    srv.valid = srv.tokens[1]  # the server rotated the setup token
    await api.status()
    assert len(fetched) == 2
    srv.valid = "none"
    with pytest.raises(OwnerSetupError, match="bad token"):
        await api.status()


async def test_passkey_link_must_be_same_origin() -> None:
    srv = Server()
    srv.passkey_url = "https://elsewhere.example.test/setup/passkey"
    api, _ = make(srv)
    with pytest.raises(OwnerSetupError, match="another address"):
        await api.passkey_link("laptop")


def test_plain_http_only_on_this_computer() -> None:
    async def token() -> SecretStr:
        return SecretStr("x")

    with pytest.raises(OwnerSetupError, match="https"):
        HttpOwnerSetup("http://hub.example.test/mcp", token)
    assert HttpOwnerSetup("http://127.0.0.1:8765/mcp", token).origin == "http://127.0.0.1:8765"


async def test_network_error_is_plain() -> None:
    def boom(rq: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def token() -> SecretStr:
        return SecretStr("x")

    api = HttpOwnerSetup(BASE, token, client=httpx.AsyncClient(
        transport=httpx.MockTransport(boom)))
    with pytest.raises(OwnerSetupError, match="did not answer"):
        await api.status()


async def test_local_mode_accepts_the_localhost_passkey_link() -> None:
    """An IP cannot be a WebAuthn RP ID: Local mode's link is on localhost, same port."""
    srv = Server()
    srv.passkey_url = "http://localhost:8765/setup/passkey/abc"
    api, _ = make(srv, "http://127.0.0.1:8765/mcp")
    assert await api.passkey_link("laptop") == srv.passkey_url
    for bad in ("http://localhost:9999/setup/passkey", "https://localhost:8765/setup/x",
                "http://owner@localhost:8765/setup/x", "http://127.0.0.2:8765/setup/x"):
        srv.passkey_url = bad
        with pytest.raises(OwnerSetupError, match="another address"):
            await api.passkey_link("laptop")
    srv.passkey_url = "http://localhost:8765/setup/passkey/abc"
    cloud, _ = make(srv)  # a cloud server never gets the localhost alias
    with pytest.raises(OwnerSetupError, match="another address"):
        await cloud.passkey_link("laptop")


async def test_kit_refill_calls() -> None:
    def handler(rq: httpx.Request) -> httpx.Response:
        body = json.loads(rq.content)
        assert body == {"password": "pw-typed"}
        if rq.url.path == "/setup/api/backup/password":
            return httpx.Response(200, json={"restic_password": "rp"})
        if rq.url.path == "/setup/api/totp/recovery-codes":
            return httpx.Response(200, json={"recovery_codes": ["x1", "y2"]})
        return httpx.Response(404, json={"error": "no such call"})

    async def token() -> SecretStr:
        return SecretStr("t")

    api = HttpOwnerSetup(BASE, token, client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))
    assert (await api.backup_password(SecretStr("pw-typed"))).get_secret_value() == "rp"
    codes = await api.new_totp_codes(SecretStr("pw-typed"))
    assert [c.get_secret_value() for c in codes] == ["x1", "y2"]
