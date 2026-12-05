"""WS-Panel test fixtures: the panel built from fakes (approvals, vault, inbox, taint,
panel sessions), a memory connector module, the real elicitation relay on a memory store
and small in-file stand-ins for the ports the panel defines itself."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.outbox import Approval, Draft
from selfmcp_core.testing.device_fakes import FakeDeviceRegistry
from selfmcp_core.testing.fakes import FakeCallLog, FakeServices
from selfmcp_core.testing.m3_fakes import (
    FakeApprovals,
    FakeAuthenticator,
    FakeInbox,
    FakePanelSessions,
    FakeTaint,
    FakeVault,
    fake_totp,
)
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.module import real_infer, real_parse_manifest
from selfmcp_server.gateway.elicit_relay import ElicitRelay, MemoryElicitStore
from selfmcp_server.modules.permissions import Permissions
from selfmcp_server.modules.permissions.access import AccessRules
from selfmcp_server.panel import Panel, PanelDeps, PanelSettings, build_panel
from selfmcp_server.panel.adapters import MemoryActivity
from selfmcp_server.panel.deps import ConnectionView
from selfmcp_server.panel.push import MemoryPushStore, PushService, Vapid

ORIGIN = "https://hub.example.test"
OWNER_ID = uuid.UUID(int=7)
# built at run time: never a literal that looks like a credential
PASSWORD = "-".join(["owner", "test", "phrase"])
TOTP_SEED = "panel" + "seed"


def _support() -> ModuleType:
    name = "selfmcp_connectors_test_support"
    if name not in sys.modules:
        path = Path(__file__).parents[1] / "connectors" / "support.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


S = _support()


class FakeLogin:
    def __init__(self, clock: FrozenClock) -> None:
        self.clock = clock
        self.attempts = 0

    def throttled(self, ip: str) -> float:
        return 0.0

    async def verify(self, password: str, totp: str, *, ip: str) -> uuid.UUID | None:
        self.attempts += 1
        ok = password == PASSWORD and totp == fake_totp(TOTP_SEED, self.clock.now())
        return OWNER_ID if ok else None


class FakeOutbox:
    """``OutboxAdmin`` stand-in: consumes the approval token like the real outbox must."""

    def __init__(self, approvals: FakeApprovals, clock: FrozenClock) -> None:
        self.approvals, self.clock = approvals, clock
        self.drafts: dict[str, Draft] = {}
        self.previews: dict[str, dict[str, Any]] = {}
        self.decisions: list[tuple[str, Approval]] = []

    def add(self, draft_id: str, tool: str, preview: dict[str, Any] | None = None,
            **kw: Any) -> Draft:
        now = self.clock.now()
        d = Draft(id=draft_id, catalog_id=1, exposed_name=tool, status="pending",
                  created_at=now, expires_at=now + timedelta(hours=24), **kw)
        self.drafts[d.id] = d
        if preview is not None:
            self.previews[d.id] = preview
        return d

    async def create_draft(self, entry: Any, args: dict[str, Any], ctx: Any) -> Draft:
        raise NotImplementedError

    async def get(self, draft_id: str) -> Draft | None:
        return self.drafts.get(draft_id)

    async def list(self, status: str | None = "pending", limit: int = 50) -> list[Draft]:
        return [d for d in self.drafts.values() if status is None or d.status == status]

    async def preview(self, draft_id: str) -> dict[str, Any] | None:
        return self.previews.get(draft_id)

    async def approve(self, draft_id: str, approval: Approval) -> None:
        d = self.drafts[draft_id]
        if d.status != "pending":
            raise ValueError("not pending")
        if approval.approve:
            if approval.token is None:
                raise PermissionError("a draft needs the human factor")
            await self.approvals.consume(approval.token, "draft.approve", draft_id)
        self.decisions.append((draft_id, approval))
        d.status = "approved" if approval.approve else "rejected"


class FakeConnections:
    def __init__(self, clock: FrozenClock) -> None:
        self.clock = clock
        self.rows: dict[uuid.UUID, ConnectionView] = {}

    def add(self, label: str, scopes: tuple[str, ...] = ("notes:read", "tools:read"),
            **kw: Any) -> ConnectionView:
        c = ConnectionView(id=uuid.uuid4(), label=label, family="claude-code", mode="compact",
                           scopes=scopes, created_at=self.clock.now(), **kw)
        self.rows[c.id] = c
        return c

    async def list(self) -> list[ConnectionView]:
        return list(self.rows.values())

    async def revoke(self, connection_id: uuid.UUID) -> bool:
        c = self.rows.get(connection_id)
        if c is None or c.revoked_at is not None:
            return False
        self.rows[connection_id] = replace(c, revoked_at=self.clock.now())
        return True

    async def set_scopes(self, connection_id: uuid.UUID, scopes: list[str]) -> bool:
        c = self.rows.get(connection_id)
        if c is None:
            return False
        self.rows[connection_id] = replace(c, scopes=tuple(scopes))
        return True


@dataclass
class PushWire:
    """Captures what would go to a push service."""

    sent: list[tuple[str, bytes, Mapping[str, str]]] = field(default_factory=list)
    status: int = 201

    async def __call__(self, endpoint: str, body: bytes, headers: Mapping[str, str]) -> int:
        self.sent.append((endpoint, body, dict(headers)))
        return self.status


@dataclass
class Env:
    clock: FrozenClock
    deps: PanelDeps
    panel: Panel
    app: FastAPI
    client: httpx.AsyncClient
    passkey: FakeAuthenticator
    approvals: FakeApprovals
    vault: FakeVault
    inbox: FakeInbox
    taint: FakeTaint
    sessions: FakePanelSessions
    outbox: FakeOutbox
    devices: FakeDeviceRegistry
    connections: FakeConnections
    calllog: FakeCallLog
    relay: ElicitRelay
    mod: Any
    orch: Any
    login: FakeLogin
    wire: PushWire
    csrf: str = ""

    @property
    def totp(self) -> str:
        return fake_totp(TOTP_SEED, self.clock.now())

    async def sign_in(self, client: httpx.AsyncClient | None = None) -> httpx.Response:
        c = client or self.client
        r = await c.post("/panel/login", data={"password": PASSWORD, "totp": self.totp},
                         headers=SAME_ORIGIN)
        assert r.status_code == 303, r.text
        page = await c.get("/panel/")
        if client is None:
            self.csrf = csrf_of(page.text)
        return page

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path)

    async def post(self, path: str, data: dict[str, str] | None = None, *,
                   headers: dict[str, str] | None = None,
                   csrf: str | None = None) -> httpx.Response:
        body = {"csrf": self.csrf if csrf is None else csrf, **(data or {})}
        return await self.client.post(path, data=body,
                                      headers=SAME_ORIGIN if headers is None else headers)

    async def approve(self, r: httpx.Response, *, totp: bool = False) -> httpx.Response:
        """Play the human on the confirm page ``r`` redirected to."""
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith("/panel/confirm/"), loc
        ch = self.approvals.challenges[loc.rsplit("/", 1)[1]]
        data = {"totp": self.totp} if totp else \
            {"credential": json.dumps(dict(self.passkey.sign(ch).credential))}
        return await self.post(loc, data)


SAME_ORIGIN = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
_CSRF = re.compile(r'name="csrf" value="([0-9a-f]{64})"')


def csrf_of(html: str) -> str:
    m = _CSRF.search(html)
    assert m, "page has no CSRF field"
    return m.group(1)


def flash_of(r: httpx.Response) -> str | None:
    m = re.search(r"[?&]m=([a-z_]+)", r.headers.get("location", ""))
    return m.group(1) if m else None


@asynccontextmanager
async def make_env(tmp_path: Path, *, origin: str = ORIGIN,
                   approvals_cls: type[FakeApprovals] = FakeApprovals) -> AsyncIterator[Env]:
    clock = FrozenClock(datetime(2026, 3, 1, 12, 0, tzinfo=UTC))
    key = ServerKey(tmp_path / "server.key")
    passkey = FakeAuthenticator()
    approvals = approvals_cls(clock=clock, totp_secret=TOTP_SEED, passkeys=[passkey])
    vault = FakeVault.unlocked(clock=clock)
    inbox, taint, sessions = FakeInbox(clock=clock), FakeTaint(clock=clock), \
        FakePanelSessions(clock=clock)
    orch = S.FakeOrchestrator()
    mod = S.make_module(tmp_path, key, clock, orch, infer=real_infer(),
                        parse_manifest=real_parse_manifest())
    relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=key,
                        server_hosts=["hub.example.test"])
    outbox = FakeOutbox(approvals, clock)
    devices = FakeServices.build().devices
    connections = FakeConnections(clock)
    calllog = FakeCallLog()
    login = FakeLogin(clock)
    wire = PushWire()
    push = PushService(MemoryPushStore(), key, Vapid.load_or_create(tmp_path / "vapid.bin", key),
                       subject=origin, transport=wire, clock=clock)
    deps = PanelDeps(
        public_url=origin, clock=clock, settings=PanelSettings(), sessions=sessions,
        login=login, approvals=approvals, vault=vault, inbox=inbox, outbox=outbox,
        questions=relay, connectors=mod, devices=devices, connections=connections,
        taint=taint, activity=MemoryActivity(calllog), push=push,
        permissions=Permissions(None), access=AccessRules(None))
    panel = build_panel(deps)
    app = FastAPI()
    app.include_router(panel.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url=origin) as client:
        yield Env(clock=clock, deps=deps, panel=panel, app=app, client=client,
                  passkey=passkey, approvals=approvals, vault=vault, inbox=inbox, taint=taint,
                  sessions=sessions, outbox=outbox, devices=devices, connections=connections,
                  calllog=calllog, relay=relay, mod=mod, orch=orch, login=login, wire=wire)


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with make_env(tmp_path) as e:
        yield e


@pytest.fixture
async def owner(env: Env) -> Env:
    await env.sign_in()
    return env


# ------------------------------------------------------------------ a populated panel

QZ = "Qz"  # every seeded display value starts with this, so tests can tell data from UI


async def seed(env: Env) -> dict[str, Any]:
    """Put one of everything the screens can show into the fakes."""
    from selfmcp_core.contracts.calllog import CallRecord
    from selfmcp_core.contracts.inbox import InboxItem
    from selfmcp_server.gateway.elicit_relay import ElicitItem

    out: dict[str, Any] = {}
    now = env.clock.now()
    env.outbox.add("d_qz1", "mail_send", preview={"to": "QzPerson", "text": "QzHello"},
                   upstream_id="qzmail", tainted=True)
    # a community connector with declared effects, network access and a notify sink
    inst = await env.mod.registry.install(S.manifest(
        "qzsvc", title="QzService", effects={"read": ["list"], "write": ["edit"]},
        network={"egress": "public"}, provides=["notify"], instances="multiple"),
        origin=S.PASTE, namespace="qzsvc")
    out["svc"] = inst
    prop = await env.mod.registry.propose_update("qzsvc", to_digest="sha256:" + "b" * 64)
    out["update"] = prop
    # the multi-step-login fixture: needs settings, then asks its questions
    fx = S.fixture_module("multi-step-login", "selfmcp_fx_login.server")
    login = await env.mod.registry.install(S.load_yaml_manifest("multi-step-login"),
                                           origin=S.IMAGE)
    env.orch.servers[login.id] = fx.build_server(leak_to_stderr=False)
    out["login"] = login
    drafts = await env.mod.review.paste("npx -y @qzacme/notes-mcp", channel="owner")
    out["draft"] = drafts[0]

    def question(qid: str, mode: str, **kw: Any) -> ElicitItem:
        return ElicitItem(
            id=qid, instance_id=inst.id, title="QzService", trust="community", mode=mode,
            message="QzWhich folder?", tool="qzsvc_list", call_id="c_1",
            principal_id="owner", connection_id=str(uuid.uuid4()), bind="b" + qid,
            status="pending", created_at=now, expires_at=now + timedelta(hours=24),
            asked_by="owner", client="QzClient", **kw)

    await env.relay.store.add_pending(question("q_form", "form", schema={
        "type": "object", "required": ["folder"], "properties": {
            "folder": {"type": "string", "title": "QzFolder"},
            "count": {"type": "integer", "title": "QzCount"},
            "deep": {"type": "boolean", "title": "QzDeep"},
            "kind": {"type": "string", "title": "QzKind", "enum": ["Qza", "Qzb"]}}}), 20)
    await env.relay.store.add_pending(question(
        "q_url", "url", url="https://qz.example.org/finish", host="qz.example.org"), 20)
    for i, topic in enumerate(("draft.expired", "auth.new_network", "connector.error")):
        await env.inbox.add(InboxItem(
            id=f"n_qz{i}", kind="notice", topic=topic, status="pending",  # type: ignore[arg-type]
            created_at=now, upstream_id=inst.id if topic == "connector.error" else None,
            body={"draft_id": "d_qz1"} if topic == "draft.expired" else
            {"network": "198.51.100.0/24"} if topic == "auth.new_network" else {}))
    dev = await env.devices.add(principal_id="owner", name="QzLaptop", kind="computer",
                                approved_by="test")
    await env.devices.report_facts(dev.id, {"os": "macos", "apps": ["obsidian"]},
                                   source="helper")
    out["device"] = dev
    conn = env.connections.add("QzClaude", device_id=dev.id, last_used_at=now,
                               last_ip="198.51.100.7")
    await env.taint.mark(conn.id, "sensitive_output")
    out["connection"] = conn
    for i, (tool, status) in enumerate((("qzsvc_list", "ok"), ("mail_send",
                                                               "pending_confirmation"),
                                        ("qzsvc_edit", "error"), ("nope", "hallucinated"))):
        await env.calllog.record(CallRecord(
            ts=now - timedelta(minutes=i), call_id=f"c_{i}", client_connection_id=conn.id,
            client_family="claude-code", client_mode="compact", protocol_version="2025-06-18",
            tool=tool, upstream="qzsvc", tier="search", via="call_tool", args_hash=b"h",
            args_size=2, duration_ms=10 + i, status=status,  # type: ignore[arg-type]
            error_code="upstream_error" if status == "error" else None,
            draft_id="d_qz1" if status == "pending_confirmation" else None,
            device_id=dev.id, principal_id="owner"))
    await env.deps.push.subscribe(OWNER_ID, push_subscription()[0], label="QzBrowser")
    return out


def push_subscription(host: str = "fcm.googleapis.com") -> tuple[dict[str, Any], Any, bytes]:
    """A browser subscription plus the receiver's private key and auth secret."""
    import os

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from selfmcp_core.contracts.approvals import b64url

    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    point = key.public_key().public_bytes(serialization.Encoding.X962,
                                          serialization.PublicFormat.UncompressedPoint)
    sub = {"endpoint": f"https://{host}/fcm/send/{uuid.uuid4().hex}",
           "keys": {"p256dh": b64url(point), "auth": b64url(auth)}}
    return sub, key, auth


@pytest.fixture
async def full(owner: Env) -> Env:
    owner.seeded = await seed(owner)  # type: ignore[attr-defined]
    return owner
