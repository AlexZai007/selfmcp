"""Devices + identity harness: auth + devices modules, memory store or a dedicated Postgres
database, a protected echo app at ``/mcp`` that returns the enriched principal + device."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from selfmcp_core.settings import Settings
from selfmcp_server.app import AppContext, create_app
from selfmcp_server.auth import AuthConfig, AuthService, get_service, make_register, protect
from selfmcp_server.auth.cimd import CimdFetcher
from selfmcp_server.auth.store import MemoryAuthStore
from selfmcp_server.auth.verifier import principal_from_token
from selfmcp_server.devices import get_registry
from selfmcp_server.devices import make_register as devices_register
from selfmcp_server.devices.config import ConsentSettings
from selfmcp_server.devices.identity import device_from_token, other_devices_from_token
from selfmcp_server.devices.registry import DeviceRegistryExt

BASE = "http://testserver"
PASSWORD = "correct horse battery staple"
SAME_ORIGIN = {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}
CLAUDE_WEB_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CLAUDE_CODE_CIMD = "https://claude.ai/oauth/claude-code-client-metadata"
TEST_IP = "192.0.2.10"


class ShiftClock:
    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, delta: timedelta) -> None:
        self.offset += delta


async def echo(scope: Scope, receive: Receive, send: Send) -> None:
    p = principal_from_token()
    d = device_from_token()
    body: dict[str, Any] = {"principal": None} if p is None else {
        "principal_id": p.principal_id, "kind": p.kind, "family": p.client_family,
        "client_verified": p.client_verified, "verified_family": p.verified_family,
        "scopes": sorted(p.scopes), "label": p.client_label,
        "device_id": str(p.device_id) if p.device_id else None,
        "device": None if d is None else {"id": str(d.id), "name": d.name, "kind": d.kind},
        "others": [o.name for o in other_devices_from_token()]}
    await JSONResponse(body)(scope, receive, send)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@dataclass
class H:
    client: TestClient
    ctx: AppContext
    svc: AuthService
    reg: DeviceRegistryExt
    clock: ShiftClock
    kind: str
    totp_secret: str = ""

    def call(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        async def run() -> Any:
            return await fn(*args, **kw)
        return self.client.portal.call(run)  # type: ignore[union-attr]

    def bootstrap_owner(self) -> None:
        _, uri = self.call(self.svc.owner.bootstrap, "owner", PASSWORD)
        self.totp_secret = pyotp.parse_uri(uri).secret

    def totp(self) -> str:
        self.clock.advance(timedelta(seconds=31))
        return pyotp.TOTP(self.totp_secret).at(self.clock.now())

    def register_client(self, name: str, redirect: str, **body: Any) -> dict[str, Any]:
        r = self.client.post("/oauth/register", json={"client_name": name,
                                                      "redirect_uris": [redirect], **body})
        assert r.status_code == 201, r.text
        return r.json()  # type: ignore[no-any-return]

    def params(self, client_id: str, redirect: str, **extra: str) -> tuple[dict[str, str], str]:
        verifier, challenge = pkce_pair()
        p = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
             "code_challenge": challenge, "code_challenge_method": "S256",
             "state": secrets.token_urlsafe(6), "resource": f"{BASE}/mcp", **extra}
        return p, verifier

    def open(self, params: dict[str, str], **headers: str) -> tuple[httpx.Response, str]:
        r = self.client.get("/oauth/authorize?" + urlencode(params), headers=headers)
        assert r.status_code == 200, r.text
        m = re.search(r'name="txn" value="([^"]+)"', r.text)
        assert m
        return r, m.group(1)

    def login(self, txn: str, *, preset: str = "full", mode: str = "compact",
              label: str = "") -> httpx.Response:
        return self.client.post("/oauth/authorize", headers=SAME_ORIGIN, data={
            "txn": txn, "password": PASSWORD, "totp": self.totp(), "preset": preset,
            "mode": mode, "label": label, "action": "approve"}, follow_redirects=False)

    @staticmethod
    def auth_field(page: httpx.Response) -> str:
        m = re.search(r'name="auth" value="([^"]+)"', page.text)
        assert m, page.text
        return m.group(1)

    def pick(self, txn: str, auth: str, **form: str) -> httpx.Response:
        return self.client.post("/oauth/authorize", headers=SAME_ORIGIN, data={
            "txn": txn, "auth": auth, "action": "approve", **form}, follow_redirects=False)

    def connect(self, client_id: str, redirect: str, *, preset: str = "full",
                secret: str | None = None, label: str = "",
                **choice: str) -> dict[str, Any]:
        """Full consent (login, device pick) + token exchange; returns the token body."""
        params, verifier = self.params(client_id, redirect)
        _, txn = self.open(params)
        step1 = self.login(txn, preset=preset, label=label)
        assert step1.status_code == 200, step1.text
        r = self.pick(txn, self.auth_field(step1), **choice)
        assert r.status_code == 302, r.text
        code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
        form = {"grant_type": "authorization_code", "client_id": client_id, "code": code,
                "code_verifier": verifier, "redirect_uri": redirect,
                "resource": f"{BASE}/mcp"}
        if secret:
            form["client_secret"] = secret
        t = self.client.post("/oauth/token", data=form)
        assert t.status_code == 200, t.text
        return t.json()  # type: ignore[no-any-return]

    def whoami(self, token: str, **headers: str) -> httpx.Response:
        return self.client.get("/mcp/", headers={"Authorization": f"Bearer {token}",
                                                 **headers})

    def device(self, name: str, **kw: Any) -> Any:
        kw.setdefault("kind", "computer")
        return self.call(self.reg.add, principal_id="owner", name=name, approved_by="cli",
                         **kw)

    def static_token(self, *, device_id: uuid.UUID | None = None, preset: str = "full",
                     family: str = "other") -> str:
        issued = self.call(self.svc.create_static_token, label="static", preset=preset,
                           family=family, device_id=device_id)
        return issued.token  # type: ignore[no-any-return]


class FakeWeb:
    def __init__(self) -> None:
        self.docs: dict[str, Any] = {}

    def serve(self, url: str, doc: Any) -> None:
        self.docs[url] = doc

    async def resolve(self, host: str, port: int) -> list[str]:
        return [TEST_IP]

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = f"https://{request.headers['host']}{request.url.raw_path.decode()}"
        return httpx.Response(200, json=self.docs[url]) if url in self.docs else (
            httpx.Response(404))


@pytest.fixture(scope="session")
def devices_db_url() -> Iterator[str]:
    import psycopg

    from selfmcp_core.db import migrate

    base = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not base:
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    name = f"devices_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _truncate(url: str) -> None:
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("TRUNCATE device_fact, device, token, auth_code, client_connection, "
                     "oauth_client, owner, auth_event RESTART IDENTITY CASCADE")


@pytest.fixture(params=["memory", pytest.param("sql", marks=pytest.mark.integration)])
def store_kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def make_h(store_kind: str, tmp_path: Path,
           request: pytest.FixtureRequest) -> Iterator[Callable[..., H]]:
    clients: list[TestClient] = []

    def build(*, consent: ConsentSettings | None = None, devices: bool = True,
              **cfg: Any) -> H:
        clock = ShiftClock()
        web = FakeWeb()
        base_cfg: dict[str, Any] = {"argon2_memory_kib": 1024, "argon2_time_cost": 1, **cfg}
        if store_kind == "sql":
            url = request.getfixturevalue("devices_db_url")
            _truncate(url)
            settings = Settings(env="test", use_fakes=True, database_url=url,  # type: ignore[arg-type]
                                data_dir=tmp_path / "data", public_url=BASE, log_json=False)
            conf = AuthConfig(store="sql", **base_cfg)
            store = None
        else:
            settings = Settings(env="test", use_fakes=True, data_dir=tmp_path / "data",
                                public_url=BASE, log_json=False)
            conf = AuthConfig(store="memory", **base_cfg)
            store = MemoryAuthStore()
        fetcher = CimdFetcher(conf, resolver=web.resolve,
                              transport=httpx.MockTransport(web.handler),
                              allow_ip=lambda ip: True)
        web.serve(CLAUDE_CODE_CIMD, {
            "client_id": CLAUDE_CODE_CIMD, "client_name": "Claude Code",
            "redirect_uris": ["http://localhost/callback"],
            "token_endpoint_auth_method": "none"})
        modules: list[Any] = [make_register(config=conf, store=store, clock=clock,
                                            fetcher=fetcher)]
        if devices:
            modules.append(devices_register(settings=consent))

        def mount(ctx: AppContext) -> None:
            ctx.mount("/mcp", protect(echo, ctx.services.token_verifier))

        modules.append(mount)
        app = create_app(settings, modules=modules)
        ctx: AppContext = app.state.ctx
        svc = get_service(ctx)
        reg = get_registry(svc)
        client = TestClient(app, base_url=BASE, client=("testclient", 50000))
        client.__enter__()
        clients.append(client)
        h = H(client=client, ctx=ctx, svc=svc, reg=reg,  # type: ignore[arg-type]
              clock=clock, kind=store_kind)
        h.bootstrap_owner()
        return h

    yield build
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def h(make_h: Callable[..., H]) -> H:
    return make_h()
