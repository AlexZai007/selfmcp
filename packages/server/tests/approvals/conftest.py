"""WS-Approve test harness: a software passkey (real P-256 signatures, so py_webauthn runs
for real without a browser), a fake outbox and one app per test."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cbor2
import pyotp
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from selfmcp_core.contracts.outbox import Approval, Draft
from selfmcp_core.settings import Settings
from selfmcp_server.app import AppContext, create_app
from selfmcp_server.auth import AuthConfig, AuthService, get_service
from selfmcp_server.auth import make_register as auth_register
from selfmcp_server.auth.store import MemoryAuthStore
from selfmcp_server.modules.approvals import (
    ApprovalsModule,
    ApprovalsSettings,
    get_module,
    make_register,
)

BASE = "http://localhost"
SAME_ORIGIN = {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}
OWNER_WORDS = " ".join(["correct", "horse", "battery", "staple"])  # built at run time


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ShiftClock:
    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, delta: timedelta) -> None:
        self.offset += delta


@dataclass
class SoftPasskey:
    """A platform authenticator in software: ES256, ``none`` attestation."""

    origin: str = BASE
    rp_id: str = "localhost"
    counting: bool = True  # False = a synced passkey whose counter stays 0
    prf: bool = False
    key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1()))
    credential_id: bytes = field(default_factory=lambda: secrets.token_bytes(16))
    sign_count: int = 0
    prf_secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))

    @property
    def id(self) -> str:
        return b64u(self.credential_id)

    def _client_data(self, kind: str, challenge: str, origin: str | None) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge,
                           "origin": origin or self.origin, "crossOrigin": False}).encode()

    def _auth_data(self, *, uv: bool, attested: bool) -> bytes:
        if self.counting:
            self.sign_count += 1
        flags = 0x01 | (0x04 if uv else 0) | (0x40 if attested else 0)
        out = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + \
            self.sign_count.to_bytes(4, "big")
        if attested:
            pub = self.key.public_key().public_numbers()
            cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: pub.x.to_bytes(32, "big"),
                                -3: pub.y.to_bytes(32, "big")})
            out += bytes(16) + len(self.credential_id).to_bytes(2, "big") + \
                self.credential_id + cose
        return out

    def create(self, options: dict[str, Any], *, uv: bool = True,
               origin: str | None = None) -> dict[str, Any]:
        cdj = self._client_data("webauthn.create", options["challenge"], origin)
        att = cbor2.dumps({"fmt": "none", "attStmt": {},
                           "authData": self._auth_data(uv=uv, attested=True)})
        return {"id": self.id, "rawId": self.id, "type": "public-key",
                "response": {"clientDataJSON": b64u(cdj), "attestationObject": b64u(att),
                             "transports": ["internal"]},
                "clientExtensionResults": {"prf": {"enabled": True}} if self.prf else {},
                "authenticatorAttachment": "platform"}

    def get(self, options: dict[str, Any], *, uv: bool = True,
            origin: str | None = None) -> dict[str, Any]:
        allowed = [c["id"] for c in options.get("allowCredentials") or []]
        if allowed and self.id not in allowed:
            raise AssertionError("this passkey is not in allowCredentials")
        cdj = self._client_data("webauthn.get", options["challenge"], origin)
        auth = self._auth_data(uv=uv, attested=False)
        sig = self.key.sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        ext: dict[str, Any] = {}
        salts = ((options.get("extensions") or {}).get("prf") or {}).get("evalByCredential")
        if self.prf and salts and self.id in salts:
            out = hashlib.sha256(self.prf_secret + b64d(salts[self.id]["first"])).digest()
            ext = {"prf": {"results": {"first": b64u(out)}}}
        return {"id": self.id, "rawId": self.id, "type": "public-key",
                "response": {"clientDataJSON": b64u(cdj), "authenticatorData": b64u(auth),
                             "signature": b64u(sig), "userHandle": None},
                "clientExtensionResults": ext, "authenticatorAttachment": "platform"}


@pytest.fixture
def soft() -> Callable[..., SoftPasskey]:
    return SoftPasskey


class FakeOutbox:
    """Just enough of ``OutboxAdmin`` for the approve page."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.drafts: dict[str, Draft] = {}
        self.approvals: list[tuple[str, Approval]] = []
        self.args: dict[str, Any] = {"to": "pat@example.test",
                                     "body": "<b>hello</b> see you at 5"}
        self.preview_chars = 600

    def add(self, draft_id: str = "", **kw: Any) -> Draft:
        now = self.clock.now()
        d = Draft(id=draft_id or "d_" + secrets.token_urlsafe(12), catalog_id=1,
                  exposed_name=kw.pop("exposed_name", "mail_send"), status="pending",
                  created_at=now, expires_at=now + timedelta(hours=24), **kw)
        self.drafts[d.id] = d
        return d

    async def get(self, draft_id: str) -> Draft | None:
        return self.drafts.get(draft_id)

    async def preview(self, draft_id: str) -> dict[str, Any] | None:
        # the shape ``OutboxService.create_draft`` seals: canonical JSON, cut at a length
        d = self.drafts[draft_id]
        canon = json.dumps(self.args, ensure_ascii=False, sort_keys=True, default=str)
        return {"tool": d.exposed_name, "title": d.title, "effect": "send",
                "tainted": d.tainted, "upstream_id": None,
                "args": canon[: self.preview_chars]}

    async def approve(self, draft_id: str, approval: Approval) -> None:
        self.approvals.append((draft_id, approval))
        self.drafts[draft_id].status = "sent" if approval.approve else "rejected"


@dataclass
class Harness:
    client: TestClient
    ctx: AppContext
    auth: AuthService
    mod: ApprovalsModule
    clock: ShiftClock
    outbox: FakeOutbox
    kind: str
    totp_secret: str = ""
    owner_id: uuid.UUID = field(default_factory=uuid.uuid4)

    def call(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        async def run() -> Any:
            return await fn(*args, **kw)
        return self.client.portal.call(run)  # type: ignore[union-attr]

    def totp(self) -> str:
        self.clock.advance(timedelta(seconds=31))  # a fresh step each time
        return pyotp.TOTP(self.totp_secret).at(self.clock.now())

    def enroll(self, key: SoftPasskey | None = None, **kw: Any) -> SoftPasskey:
        key = key or SoftPasskey()
        opts, state = self.call(self.mod.passkeys.registration_options, self.owner_id, "owner")
        new = self.call(self.mod.passkeys.verify_registration, key.create(opts), state)
        self.call(self.mod.passkeys.add, new, **kw)
        return key

    def open(self, item_id: str) -> dict[str, Any]:
        r = self.client.get(f"/i/{item_id}")
        assert r.status_code == 200, r.text
        m = re.search(r'<script type="application/json" id="d">(.*?)</script>', r.text, re.S)
        if m:
            data: dict[str, Any] = json.loads(m.group(1))
        else:
            data = {"challenge": re.search(r'name="challenge" value="([^"]+)"', r.text)[1],  # type: ignore[index]
                    "csrf": re.search(r'name="csrf" value="([^"]+)"', r.text)[1]}  # type: ignore[index]
        data["html"] = r.text
        return data

    def decide(self, item_id: str, key: SoftPasskey, *, decision: str = "approve",
               page: dict[str, Any] | None = None, **get_kw: Any) -> Any:
        page = page or self.open(item_id)
        return self.client.post(f"/i/{item_id}", headers=SAME_ORIGIN, json={
            "challenge": page["challenge"], "csrf": page["csrf"], "decision": decision,
            "credential": key.get(page["publicKey"], **get_kw)})


@pytest.fixture(scope="session")
def approvals_db_url() -> Iterator[str]:
    import psycopg

    from selfmcp_core.db import migrate

    admin = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not admin:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required (SELFMCP_REQUIRE_DB=1)")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=admin).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_approve_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["memory", pytest.param("sql", marks=pytest.mark.integration)])
def store_kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def make_harness(store_kind: str, tmp_path: Path,
                 request: pytest.FixtureRequest) -> Iterator[Callable[..., Harness]]:
    clients: list[TestClient] = []

    def build(*, public_url: str = BASE, modules: tuple[str, ...] = (),
              peer: tuple[str, int] = ("testclient", 50000), **kw: Any) -> Harness:
        clock = ShiftClock()
        common: dict[str, Any] = {"env": "test", "use_fakes": True, "log_json": False,
                                  "data_dir": tmp_path / "data", "public_url": public_url}
        if store_kind == "sql":
            import psycopg

            url = request.getfixturevalue("approvals_db_url")
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("TRUNCATE approval, passkey, connection_network, token, device, "
                             "client_connection, owner, auth_event RESTART IDENTITY CASCADE")
            settings = Settings(database_url=url, **common)
            store = None
        else:
            settings = Settings(**common)
            store = MemoryAuthStore()
        conf = AuthConfig(argon2_memory_kib=1024, argon2_time_cost=1,
                          store="sql" if store_kind == "sql" else "memory")
        outbox = FakeOutbox(clock)
        app = create_app(
            settings, services={"outbox": outbox},
            modules=[auth_register(config=conf, store=store, clock=clock), *modules,
                     make_register(settings=ApprovalsSettings(
                         store="sql" if store_kind == "sql" else "memory"), **kw)])
        ctx: AppContext = app.state.ctx
        client = TestClient(app, base_url=public_url, client=peer)
        client.__enter__()
        clients.append(client)
        h = Harness(client=client, ctx=ctx, auth=get_service(ctx), mod=get_module(ctx),
                    clock=clock, outbox=outbox, kind=store_kind)
        owner, uri = h.call(h.auth.owner.bootstrap, "owner", OWNER_WORDS)
        h.owner_id, h.totp_secret = owner.id, pyotp.parse_uri(uri).secret
        return h

    yield build
    for c in clients:
        c.__exit__(None, None, None)


@pytest.fixture
def h(make_harness: Callable[..., Harness]) -> Harness:
    return make_harness()
