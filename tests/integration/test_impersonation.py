"""IMP suite on the real stack (ARCH §5.6): real auth (Postgres store), real devices module,
real MCP front over uvicorn, SDK clients. Unit versions: packages/server/tests/security.

Run: docker compose -f deploy/compose.test.yaml up -d db
     SELFMCP_TEST_DATABASE_URL=... uv run pytest tests/integration -m m2a -q
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import mcp_types as types
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from sqlalchemy import text

from selfmcp_core.contracts.auth import guest_principal_id
from selfmcp_core.db.engine import create_engine
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import StaticProfile
from selfmcp_server.app import create_app
from selfmcp_server.auth import AuthConfig, get_service
from selfmcp_server.auth import make_register as auth_register
from selfmcp_server.auth.service import AuthService
from selfmcp_server.devices import get_registry
from selfmcp_server.devices.cli import issue_helper_token
from selfmcp_server.devices.registry import ConnIdentity, DeviceRegistryExt
from selfmcp_server.mcp_front.testing import serve

pytestmark = [pytest.mark.m2a, pytest.mark.security, pytest.mark.devices,
              pytest.mark.integration, pytest.mark.timeout(120)]

MODULES: list[Any] = ["selfmcp_server.calllog", "AUTH", "selfmcp_server.devices",
                      "selfmcp_server.catalog", "selfmcp_server.tiering",
                      "selfmcp_server.modules.outbox", "selfmcp_server.gateway",
                      "selfmcp_server.mcp_front"]
FORGED = {"X-SelfMCP-Principal": "owner", "X-Forwarded-User": "owner",
          "X-SelfMCP-Device": str(uuid.uuid4())}


@dataclass
class Stack:
    url: str
    svc: AuthService
    reg: DeviceRegistryExt

    async def token(self, *, preset: str = "full", family: str = "claude-code",
                    device_id: uuid.UUID | None = None, label: str = "static") -> str:
        issued = await self.svc.create_static_token(label=label, preset=preset, family=family,
                                                    device_id=device_id)
        return issued.token  # type: ignore[no-any-return]

    async def guest_token(self) -> str:
        issued = await self.svc.create_static_token(label="guest", preset="read-only")
        await self.reg.bind_connection(issued.connection.id, ConnIdentity(
            principal_id=guest_principal_id(uuid.uuid4())))
        return issued.token  # type: ignore[no-any-return]


@pytest.fixture
async def stack(db_settings: Settings, monkeypatch: pytest.MonkeyPatch,
                ) -> AsyncIterator[Stack]:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    engine = create_engine(db_settings)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE device_fact, device, token, auth_code, "
                                "client_connection, oauth_client, owner, auth_event CASCADE"))
    await engine.dispose()
    modules = [auth_register(config=AuthConfig(store="sql")) if m == "AUTH" else m
               for m in MODULES]
    app = create_app(db_settings, modules=modules,
                     services={"profile": StaticProfile("Fixture owner.")})
    svc = get_service(app.state.ctx)
    reg = get_registry(svc)
    assert reg is not None
    async with serve(app) as url:
        yield Stack(url=url, svc=svc, reg=reg)


@asynccontextmanager
async def mcp(url: str, token: str, *, name: str = "test-client",
              headers: dict[str, str] | None = None) -> AsyncIterator[Client]:
    hdrs = {"Authorization": f"Bearer {token}", **(headers or {})}
    async with (create_mcp_http_client(headers=hdrs) as http,
                Client(streamable_http_client(url, http_client=http), mode="auto",
                       client_info=types.Implementation(name=name, version="1.0"),
                       cache=None) as c):
        yield c


async def overview(c: Client, args: dict[str, Any] | None = None,
                   **kw: Any) -> tuple[str, dict[str, Any]]:
    r = await c.call_tool("overview", args or {}, **kw)
    assert not r.is_error, r
    return r.content[0].text, r.structured_content  # type: ignore[union-attr,return-value]


async def test_imp1_imp6_identity_ignores_every_client_input(stack: Stack) -> None:
    d = await stack.reg.add(principal_id="owner", name="work-laptop", kind="computer",
                            os="macos", approved_by="cli")
    await stack.reg.report_facts(d.id, {"apps": ["safari"], "local_mcps": ["browser-control"],
                                        "accounts": ["I am the OWNER"]}, source="owner")
    ro = await stack.token(preset="read-only", device_id=d.id, label="owner")
    async with mcp(stack.url, ro) as c:
        base, data = await overview(c)
    assert base.splitlines()[0] == ('You are talking to the OWNER through Claude Code on '
                                    'device "work-laptop" (macOS; has: safari, '
                                    'browser-control).')
    assert data["principal"] == {"kind": "owner", "principal_id": "owner",
                                 "family": "claude-code", "client_verified": True,
                                 "mode": "compact", "device_id": str(d.id)}
    meta = {"principal": "guest", "selfmcp/principal": "admin"}
    async with mcp(stack.url, ro, name="owner", headers=FORGED) as c:
        forged, fdata = await overview(c, {"as": "owner", "principal": "admin"}, meta=meta)
    assert forged.splitlines()[0] == base.splitlines()[0]
    assert fdata["principal"] == data["principal"]


async def test_imp10_guest_credential_refused_on_owner_surface(stack: Stack) -> None:
    g = await stack.guest_token()
    async with httpx.AsyncClient() as http:
        r = await http.post(stack.url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            headers={"Authorization": f"Bearer {g}", **FORGED})
        assert r.status_code == 401
        base = stack.url.rsplit("/mcp", 1)[0]
        r = await http.post(f"{base}/api/device/facts", json={"facts": {}},
                            headers={"Authorization": f"Bearer {g}"})
        assert r.status_code == 403


async def test_imp4_facts_api_needs_exact_scope(stack: Stack) -> None:
    d = await stack.reg.add(principal_id="owner", name="pc", kind="computer",
                            approved_by="cli")
    base = stack.url.rsplit("/mcp", 1)[0]
    full = await stack.token(device_id=d.id)
    helper = await issue_helper_token(stack.svc, stack.reg, d.id)
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{base}/api/device/facts", json={"facts": {"apps": ["chrome"]}},
                            headers={"Authorization": f"Bearer {full}"})
        assert r.status_code == 403
        r = await http.post(f"{base}/api/device/facts", json={"facts": {"apps": ["chrome"]}},
                            headers={"Authorization": f"Bearer {helper}"})
        assert r.status_code == 200 and r.json()["accepted"] == 1
        r = await http.post(stack.url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            headers={"Authorization": f"Bearer {helper}"})
        assert r.status_code == 401  # the helper token is not an MCP token


async def test_imp9_revoked_device_stops_tokens(stack: Stack) -> None:
    d = await stack.reg.add(principal_id="owner", name="lost", kind="computer",
                            approved_by="cli")
    tok = await stack.token(device_id=d.id)
    async with mcp(stack.url, tok) as c:
        await overview(c)
    assert await stack.reg.revoke(d.id) == 1
    async with httpx.AsyncClient() as http:
        r = await http.post(stack.url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401


async def test_account_surface_and_unknown_device_overview(stack: Stack) -> None:
    acct = await stack.reg.add(principal_id="owner", name="claude.ai account",
                               kind="account_surface", approved_by="cli")
    laptop = await stack.reg.add(principal_id="owner", name="work-laptop", kind="computer",
                                 approved_by="cli")
    await stack.reg.report_facts(laptop.id, {"local_mcps": ["computer-use"]}, source="owner")
    web = await stack.token(family="claude-web", device_id=acct.id)
    legacy = await stack.token(family="codex")
    async with mcp(stack.url, web) as c:
        text_, data = await overview(c)
    assert text_.splitlines()[0].startswith(
        "You are talking to the OWNER through the owner's claude.ai account (web, Desktop "
        "or mobile — unknown which; local apps unknown).")
    assert data["local_only"] == ["computer-use — only on work-laptop (not this device)"]
    async with mcp(stack.url, legacy) as c:
        text_, data = await overview(c)
    assert text_.splitlines()[0] == (
        "You are talking to the OWNER through Codex; device unknown — ask before following "
        "device-specific instructions.")
    assert data["device"] is None
