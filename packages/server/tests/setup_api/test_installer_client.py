"""The installer's real HTTP clients against the real routes (ADR 0071): the wire format
of ``wizard.owner_api.HttpOwnerSetup`` and ``upload.http.HttpInstallerApi`` matches
``/setup/api/*``; owner approval is the server's decision, not the client's."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from selfmcp_core.settings import Settings
from selfmcp_installer.device.hub import HubError, OwnerSession, check_binding
from selfmcp_installer.upload.http import HttpInstallerApi, SessionExpired
from selfmcp_installer.wizard.owner_api import HttpOwnerSetup, OwnerSetupError
from selfmcp_server.app import create_app
from selfmcp_server.setup_api import get_service

URL = "http://127.0.0.1:8765/mcp"
PASSWORD = "correct horse battery staple"


@pytest.fixture
def app(settings: Settings, vault24: Any) -> Any:
    app = create_app(settings)
    with TestClient(app):
        svc = get_service(app.state.ctx)
        svc.deps.refresh()
        svc.deps.vault = vault24
        yield app


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=30)


async def owner_setup(app: Any) -> tuple[HttpOwnerSetup, pyotp.TOTP]:
    svc = get_service(app.state.ctx)

    async def token() -> SecretStr:
        return SecretStr(svc.tokens.issue())

    setup = HttpOwnerSetup(URL, token, client=client(app))
    assert (await setup.status()).owner_exists is False
    phrase = await setup.create_owner(SecretStr(PASSWORD), None)
    assert len(phrase.split()) == 24
    enrol = await setup.totp_begin()
    totp = pyotp.TOTP(enrol.secret.get_secret_value())
    got = await setup.totp_confirm(totp.now())
    assert got.ok and len(got.recovery_codes) == 10
    with pytest.raises(OwnerSetupError, match="without a passkey"):
        await setup.passkey_link("laptop")
    await setup.set_statistics(True)
    res = await setup.set_backup("none", {}, {})
    assert res.ok and res.restic_password is None
    # the setup is closed: the token was used up; a new one (fetched on the 401)
    # reads the status but cannot change a choice
    with pytest.raises(OwnerSetupError, match="finished"):
        await setup.set_backup("none", {}, {})
    st = await setup.status()
    assert st.owner_exists and st.totp and st.statistics is True and st.backup == "none"
    return setup, totp


def next_code(totp: pyotp.TOTP, steps: int = 1) -> str:
    return totp.at(datetime.now(UTC) + timedelta(seconds=30 * steps))


async def test_owner_setup_then_installer_api(app: Any) -> None:
    _, totp = await owner_setup(app)
    api = HttpInstallerApi(URL, client=lambda: client(app))
    with pytest.raises(HubError, match="wrong"):
        await api.sign_in(SecretStr(PASSWORD), totp.now())  # spent by the confirm step
    owner = await api.sign_in(SecretStr(PASSWORD), next_code(totp))
    assert owner.factor == "totp" and owner.cookie.get_secret_value()

    dev = await api.register_device(owner, name="lab-mac", os="macos",
                                    facts={"apps": ["claude-code", "codex"], "os": "macos"})
    assert dev.accepted == 3 and dev.dropped == 0
    for purpose in ("helper", "verify"):
        tok = check_binding(await api.issue_token(owner, device_id=dev.id,
                                                  purpose=purpose), dev.id, purpose)
        assert tok.token.get_secret_value()
    local = check_binding(await api.issue_token(owner, device_id=dev.id,
                                                purpose="local_client", client="cursor"),
                          dev.id, "local_client")
    conns = {c.connection_id: c for c in await api.connections(owner)}
    assert conns[local.connection_id].device_id == dev.id
    assert conns[local.connection_id].client_family == "other"

    value = "v" + secrets.token_hex(10)
    ref = await api.put_secret(owner, title="Wifi password", value=SecretStr(value))
    cref = await api.put_secret(owner, title="mcp-x API_KEY", value=SecretStr(value + "c"),
                                kind="connector")
    did = await api.create_draft(owner, manifest={"id": "x", "title": "X"},
                                 secret_refs={"api_key": cref}, origin="config file")
    assert did.startswith("d_")
    with pytest.raises(HubError, match="panel"):
        await api.read_secret(owner, ref)
    doc = await api.put_document(owner, title="ID card", filename="id.png",
                                 data=b"\x89PNG" + secrets.token_bytes(32))
    assert doc
    data = b"# Welcome\n"
    assert await api.put_file(owner, server_path="vaults/Notes/Welcome.md", data=data) \
        == hashlib.sha256(data).hexdigest()
    assert await api.manifest(owner) == {"vaults/Notes/Welcome.md":
                                         hashlib.sha256(data).hexdigest()}
    backup = await api.backup_status(owner)
    assert backup.target == "none" and not backup.verified


async def test_old_sign_in_asks_again_for_owner_acts(app: Any) -> None:
    _, totp = await owner_setup(app)
    svc = get_service(app.state.ctx)
    asked: list[int] = []
    api = HttpInstallerApi(URL, client=lambda: client(app))

    async def reauth() -> OwnerSession:
        asked.append(1)
        return await api.sign_in(SecretStr(PASSWORD),
                                 totp.at(datetime.now(UTC) + timedelta(hours=2)))

    owner = await api.sign_in(SecretStr(PASSWORD), next_code(totp))
    dev = await api.register_device(owner, name="lab-mac", os="macos", facts={})

    class Later:
        def now(self) -> datetime:
            return datetime.now(UTC) + timedelta(hours=2)

    later = Later()
    svc.clock = svc.sessions.clock = later  # type: ignore[assignment]
    svc.deps.auth.owner.clock = later  # the next sign-in's code is two hours later too
    with pytest.raises(SessionExpired):
        await api.issue_token(owner, device_id=dev.id, purpose="verify")
    api.reauth = reauth
    tok = await api.issue_token(owner, device_id=dev.id, purpose="verify")
    assert asked == [1] and tok.device_id == dev.id
    # the old session object maps to the new sign-in from now on
    assert api.current(owner).session_id != owner.session_id


async def test_a_forged_session_gets_nothing(app: Any) -> None:
    await owner_setup(app)
    api = HttpInstallerApi(URL, client=lambda: client(app))
    fake = OwnerSession(session_id="x", authenticated_at=datetime.now(UTC), factor="passkey",
                        cookie=SecretStr("smcp_inst_" + secrets.token_urlsafe(32)))
    with pytest.raises(SessionExpired):
        await api.register_device(fake, name="evil", os="macos", facts={})
    with pytest.raises(SessionExpired):
        await api.issue_token(fake, device_id=UUID(int=1), purpose="helper")
