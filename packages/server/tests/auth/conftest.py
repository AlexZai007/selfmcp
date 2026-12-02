"""Auth test harness: one app per test, memory store or a dedicated Postgres database."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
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
from selfmcp_server.auth import (
    AuthConfig,
    AuthService,
    get_service,
    make_register,
    principal_from_token,
    protect,
)
from selfmcp_server.auth.cimd import CimdFetcher, is_public_ip
from selfmcp_server.auth.store import MemoryAuthStore

BASE = "http://testserver"
PASSWORD = "correct horse battery staple"
TEST_IP = "192.0.2.10"  # TEST-NET-1; allowed only by the test fetcher's predicate
SAME_ORIGIN = {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}


class ShiftClock:
    """Wall clock plus an offset (the SDK bearer check compares with real time)."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, delta: timedelta) -> None:
        self.offset += delta


# ---------------------------------------------------------------- fake CIMD hosting
@dataclass
class FakeWeb:
    """CIMD documents served through an httpx MockTransport; records every request."""

    docs: dict[str, Any] = field(default_factory=dict)
    dns: dict[str, list[str]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def serve(self, url: str, doc: Any, ip: str = TEST_IP) -> None:
        self.docs[url] = doc
        self.dns[urlsplit(url).hostname or ""] = [ip]

    async def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.dns:
            raise OSError("no such host")
        return self.dns[host]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = f"https://{request.headers['host']}{request.url.raw_path.decode()}"
        if url not in self.docs:
            return httpx.Response(404)
        doc = self.docs[url]
        if isinstance(doc, httpx.Response):
            return doc
        return httpx.Response(200, json=doc)

    def fetcher(self, config: AuthConfig, *, strict: bool = False) -> CimdFetcher:
        allow = is_public_ip if strict else (lambda ip: ip == TEST_IP or is_public_ip(ip))
        return CimdFetcher(config, resolver=self.resolve,
                           transport=httpx.MockTransport(self.handler), allow_ip=allow)


# ---------------------------------------------------------------- protected echo app
async def echo_principal(scope: Scope, receive: Receive, send: Send) -> None:
    p = principal_from_token()
    body = {"principal": None} if p is None else {
        "connection_id": str(p.connection_id), "family": p.client_family,
        "label": p.client_label, "mode": p.mode, "scopes": sorted(p.scopes),
        "token_kind": p.token_kind, "eval_run_id": p.eval_run_id, "kind": p.kind}
    await JSONResponse(body)(scope, receive, send)


def config(**kw: Any) -> AuthConfig:
    base: dict[str, Any] = {"argon2_memory_kib": 1024, "argon2_time_cost": 1}
    base.update(kw)
    return AuthConfig(**base)


@dataclass
class Harness:
    client: TestClient
    ctx: AppContext
    svc: AuthService
    clock: ShiftClock
    web: FakeWeb
    kind: str
    totp_secret: str = ""

    # ---- helpers
    def call(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        async def run() -> Any:
            return await fn(*args, **kw)
        return self.client.portal.call(run)  # type: ignore[union-attr]

    def bootstrap_owner(self) -> None:
        _, uri = self.call(self.svc.owner.bootstrap, "owner", PASSWORD)
        self.totp_secret = pyotp.parse_uri(uri).secret

    def totp(self) -> str:
        self.clock.advance(timedelta(seconds=31))  # a fresh step each time (replay guard)
        return pyotp.TOTP(self.totp_secret).at(self.clock.now())

    def static_token(self, **kw: Any) -> str:
        kw.setdefault("label", "test")
        return self.call(self.svc.create_static_token, **kw).token  # type: ignore[no-any-return]

    def register(self, **body: Any) -> dict[str, Any]:
        body.setdefault("client_name", "Test client")
        r = self.client.post("/oauth/register", json=body)
        assert r.status_code == 201, r.text
        return r.json()  # type: ignore[no-any-return]

    def open_consent(self, params: dict[str, str]) -> tuple[httpx.Response, str]:
        r = self.client.get("/oauth/authorize?" + urlencode(params))
        assert r.status_code == 200, r.text
        m = re.search(r'name="txn" value="([^"]+)"', r.text)
        assert m
        return r, m.group(1)

    def approve(self, params: dict[str, str], *, preset: str = "full",
                mode: str | None = None, password: str = PASSWORD,
                totp: str | None = None, headers: dict[str, str] | None = None,
                action: str = "approve") -> httpx.Response:
        _, txn = self.open_consent(params)
        form = {"txn": txn, "password": password, "totp": totp or self.totp(),
                "preset": preset, "action": action, "label": ""}
        if mode:
            form["mode"] = mode
        return self.client.post("/oauth/authorize", data=form,
                                headers=SAME_ORIGIN if headers is None else headers,
                                follow_redirects=False)

    def authorize(self, client_id: str, redirect_uri: str, **kw: Any) -> tuple[str, str]:
        """Full browser leg; returns (code, verifier)."""
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(8)
        params = {"response_type": "code", "client_id": client_id,
                  "redirect_uri": redirect_uri, "code_challenge": challenge,
                  "code_challenge_method": "S256", "state": state,
                  "resource": f"{BASE}/mcp"}
        params.update(kw.pop("extra", {}))
        r = self.approve(params, **kw)
        assert r.status_code == 302, r.text
        loc = r.headers["location"]
        assert loc.startswith(redirect_uri.split("?")[0]), loc
        q = parse_qs(urlsplit(loc).query)
        assert q["state"] == [state] and q["iss"] == [BASE], q
        return q["code"][0], verifier

    def token(self, **form: str) -> httpx.Response:
        return self.client.post("/oauth/token", data=form)

    def whoami(self, token: str) -> httpx.Response:
        return self.client.get("/mcp/", headers={"Authorization": f"Bearer {token}"})


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


# ---------------------------------------------------------------- Postgres (dedicated DB)
@pytest.fixture(scope="session")
def auth_db_url() -> Iterator[str]:
    """Own database for auth tests, so truncating auth tables never touches other suites."""
    import os

    import psycopg

    from selfmcp_core.db import migrate

    admin = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not admin:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required (SELFMCP_REQUIRE_DB=1)")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=admin).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_auth_{uuid.uuid4().hex[:10]}"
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
        conn.execute("TRUNCATE token, auth_code, client_connection, oauth_client, owner, "
                     "auth_event RESTART IDENTITY CASCADE")


@pytest.fixture(params=["memory", pytest.param("sql", marks=pytest.mark.integration)])
def store_kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def make_harness(store_kind: str, tmp_path: Path,
                 request: pytest.FixtureRequest) -> Iterator[Callable[..., Harness]]:
    clients: list[TestClient] = []

    def build(*, public_url: str = BASE, strict_cimd: bool = False,
              peer: tuple[str, int] = ("testclient", 50000), **cfg: Any) -> Harness:
        clock = ShiftClock()
        web = FakeWeb()
        if store_kind == "sql":
            url = request.getfixturevalue("auth_db_url")
            _truncate(url)
            settings = Settings(env="test", use_fakes=True, database_url=url,  # type: ignore[arg-type]
                                data_dir=tmp_path / "data", public_url=public_url,
                                log_json=False)
            conf = config(store="sql", **cfg)
            store = None
        else:
            settings = Settings(env="test", use_fakes=True, data_dir=tmp_path / "data",
                                public_url=public_url, log_json=False)
            conf = config(store="memory", **cfg)
            store = MemoryAuthStore()
        reg = make_register(config=conf, store=store, clock=clock,
                            fetcher=web.fetcher(conf, strict=strict_cimd))

        def mount(ctx: AppContext) -> None:
            ctx.mount("/mcp", protect(echo_principal, ctx.services.token_verifier))

        app = create_app(settings, modules=[reg, mount])
        ctx: AppContext = app.state.ctx
        svc = get_service(ctx)
        client = TestClient(app, base_url=public_url.rstrip("/"), client=peer)
        client.__enter__()
        clients.append(client)
        return Harness(client=client, ctx=ctx, svc=svc, clock=clock, web=web, kind=store_kind)

    yield build
    for c in clients:
        c.__exit__(None, None, None)
