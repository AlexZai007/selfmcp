"""WS-C6 fixes in the front: F1 (views follow scopes + allow-list), F8 (device snapshot on
the call context), F12 (``connect`` takes pasted text, offline, through the connector
service)."""

from __future__ import annotations

import dataclasses
import socket
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from selfmcp_core.contracts import Principal
from selfmcp_core.settings import Settings
from selfmcp_core.testing.device_fakes import FakeDeviceRegistry, device_view
from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.auth.scopes import preset_scopes
from selfmcp_server.mcp_front.server import ConnectOutcome, FrontServer
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES
from selfmcp_server.mcp_front.testing import TokenMapVerifier, client, serve

from .conftest import Stack, build_stack

PV = "2026-07-28"
WRITE_OR_SEND = {"media__veo_create", "media__imagen_run", "tg__send_message"}




class Services:
    """The stack's services plus the slots WS-C3/WS-C5 fill later."""

    def __init__(self, base: Any, **extra: Any) -> None:
        self._base = base
        self._extra = extra

    def __getattr__(self, name: str) -> Any:
        if name in self._extra:
            return self._extra[name]
        return getattr(self._base, name)

    def require(self, name: str) -> Any:
        value = getattr(self, name)
        assert value is not None, name
        return value


def front(stack: Stack, **extra: Any) -> FrontServer:
    svc = Services(stack.app.state.ctx.services, **extra)
    return FrontServer(lambda: svc)


def read_only(mode: str = "full") -> Principal:
    return principal(family="claude-code", mode=mode,  # type: ignore[arg-type]
                     scopes=preset_scopes("read-only"))


# ------------------------------------------------------------------ F1

async def test_read_only_token_sees_no_write_or_send_tool(stack: Stack) -> None:
    f = front(stack)
    ro = read_only()
    listed = {t["name"] for t in await f.list_tools(ro)}
    assert not listed & WRITE_OR_SEND
    assert "notes_search" in listed and set(SERVICE_TOOL_NAMES) <= listed
    # the same principal with full scopes sees them (the cache key includes the scopes)
    full = {t["name"] for t in await f.list_tools(dataclasses.replace(ro, scopes=frozenset(
        {"mcp"})))}
    assert full >= WRITE_OR_SEND
    assert not {t["name"] for t in await f.list_tools(ro)} & WRITE_OR_SEND


async def test_read_only_search_get_tool_and_resource(stack: Stack) -> None:
    f = front(stack)
    ro = read_only("compact")
    for q in ("video", "видео", "send message", "telegram"):
        r = await f.call(ro, "search_tools", {"query": q}, protocol_version=PV)
        names = {t["name"] for t in (r.structured or {}).get("tools", [])}
        assert not names & WRITE_OR_SEND, (q, names)
    r = await f.call(ro, "get_tool", {"name": "tg__send_message"}, protocol_version=PV)
    assert r.is_error and (r.structured or {})["error"] == "insufficient_scope"
    r = await f.call(ro, "get_tool", {"name": "notes_search"}, protocol_version=PV)
    assert not r.is_error
    md = await f.catalog_markdown(ro)
    assert "notes_search" in md and not any(n in md for n in WRITE_OR_SEND)
    assert "tg__send_message" in await f.catalog_markdown(principal())


async def test_hidden_tools_never_suggested_as_candidates(stack: Stack) -> None:
    f = front(stack)
    ro = read_only("compact")
    r = await f.call(ro, "call_tool", {"name": "tg__send_mesage", "arguments": {}},
                     protocol_version=PV)
    assert r.is_error and "tg__send_message" not in str(r.content)
    r = await f.call(ro, "tg__send_mesage", {}, protocol_version=PV)
    assert r.is_error and "tg__send_message" not in str(r.content)
    r = await f.call(ro, "get_tool", {"name": "tg__send_mesage"}, protocol_version=PV)
    assert "tg__send_message" not in str(r.content)
    assert stack.dispatcher.calls == []


async def test_get_tool_typo_onto_hidden_tool_is_unknown(stack: Stack) -> None:
    f = front(stack)
    ro = read_only("compact")
    r = await f.call(ro, "get_tool", {"name": "tg__send_mesage"}, protocol_version=PV)
    # same answer as call_tool: unknown, never "insufficient_scope" (would confirm it)
    assert r.is_error and (r.structured or {})["error"] == "unknown_tool"
    r = await f.call(ro, "call_tool", {"name": "tg__send_mesage", "arguments": {}},
                     protocol_version=PV)
    assert (r.structured or {})["error"] == "unknown_tool"


async def test_typo_repair_runs_over_visible_tools(stack: Stack) -> None:
    store = stack.app.state.ctx.services.catalog
    ro = read_only("compact")
    # "media__veo_creat" is closest to the hidden write tool; read-only resolves nothing
    # hidden, and an owner still gets the repair.
    hidden = await store.resolve("media__veo_creat", principal=ro)
    assert hidden.entry is None or hidden.entry.exposed_name not in WRITE_OR_SEND
    owner = await store.resolve("media__veo_creat", principal=principal())
    assert owner.entry is not None and owner.entry.exposed_name == "media__veo_create"
    # an exact hidden name still resolves, so the caller can say insufficient_scope
    exact = await store.resolve("tg__send_message", principal=ro)
    assert exact.entry is not None and exact.how == "exact"


async def test_catalog_resource_over_http_is_filtered(settings: Settings) -> None:
    ro = read_only("compact")
    s = build_stack(settings, token_verifier=TokenMapVerifier({"tok-ro": ro}))
    await s.sync()
    async with serve(s.app) as url, client(url, "tok-ro") as c:
        res = await c.list_resources()
        assert "may call" in (res.resources[0].description or "")
        text = (await c.read_resource("self://catalog")).contents[0].text
        assert "notes_search" in text and not any(n in text for n in WRITE_OR_SEND)


async def test_overview_capability_map_follows_scopes(stack: Stack) -> None:
    f = front(stack)
    ro = await f.call(read_only("compact"), "overview", {}, protocol_version=PV)
    owner = await f.call(principal(), "overview", {}, protocol_version=PV)
    assert "media" in str(owner.content)
    assert "media" not in str(ro.content)


async def test_upstream_allow_list_filters_every_view(stack: Stack) -> None:
    f = front(stack)
    p = Principal(connection_id=uuid.uuid4(), client_family="claude-code",
                           client_label="t", mode="full", scopes=frozenset({"mcp"}),
                           token_kind="static", upstream_allow=frozenset({"notes"}))
    listed = {t["name"] for t in await f.list_tools(p)}
    assert "notes_search" in listed and not listed & WRITE_OR_SEND
    r = await f.call(p, "search_tools", {"query": "video"}, protocol_version=PV)
    assert not {t["name"] for t in (r.structured or {}).get("tools", [])} & WRITE_OR_SEND
    r = await f.call(p, "get_tool", {"name": "media__veo_create"}, protocol_version=PV)
    assert r.is_error


# ------------------------------------------------------------------ F8 device snapshot

async def test_call_context_carries_the_principals_device(stack: Stack) -> None:
    reg = FakeDeviceRegistry()
    mine = device_view("laptop")
    other = device_view("guest-box", principal_id=f"guest:{uuid.uuid4()}")
    gone = dataclasses.replace(device_view("old"), revoked_at=datetime.now(UTC))
    for d in (mine, other, gone):
        reg.devices[d.id] = d
    f = front(stack, devices=reg)
    for dev_id, expect in ((mine.id, mine), (other.id, None), (gone.id, None),
                           (uuid.uuid4(), None), (None, None)):
        await f.call(principal(device_id=dev_id), "notes_search", {"query": "x"},
                     protocol_version=PV)
        ctx = stack.dispatcher.calls[-1][2]
        assert ctx.device == expect, dev_id
        assert ctx.principal_id == "owner"


# ------------------------------------------------------------------ F12 connect

class FakeConnect:
    def __init__(self, outcome: ConnectOutcome) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def connect(self, text: str, *, principal: Principal, reason: str | None,
                      channel: str) -> ConnectOutcome:
        self.calls.append({"text": text, "principal": principal, "reason": reason,
                           "channel": channel})
        return self.outcome


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Any outbound connection or DNS lookup during the test is recorded and refused."""
    seen: list[tuple[str, Any]] = []

    def refuse(kind: str):  # type: ignore[no-untyped-def]
        def inner(*a: Any, **kw: Any) -> Any:
            seen.append((kind, a[:2]))
            raise OSError(f"outbound {kind} refused in this test")
        return inner

    monkeypatch.setattr(socket, "getaddrinfo", refuse("dns"))
    monkeypatch.setattr(socket, "create_connection", refuse("connect"))
    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("connect"))
    return seen


PASTES = [
    "https://mcp.example.com/mcp",
    "npx -y @example/mcp-server --api-key sk-planted-0000000000000000",
    "uvx example-mcp",
    "docker run -i --rm ghcr.io/example/mcp:1.2.3",
    "https://git.example.org/someone/some-mcp.git",
    '{"mcpServers": {"x": {"command": "npx", "args": ["-y", "pkg"]}}}',
]


@pytest.mark.parametrize("text", PASTES)
async def test_connect_paste_goes_to_review_offline(stack: Stack, no_network: list,
                                                    text: str) -> None:
    svc = FakeConnect(ConnectOutcome("review", "Draft ready for the owner to review.",
                                     link="/panel/connect/review/r_1", detected="npm"))
    f = front(stack, connectors=svc)
    r = await f.call(principal(), "connect", {"service": text, "reason": "needs it"},
                     protocol_version=PV)
    assert not r.is_error
    (call,) = svc.calls
    assert call["text"] == text and call["channel"] == "model" and call["reason"] == "needs it"
    assert r.structured == {"result": "review", "link": "/panel/connect/review/r_1",
                            "connected": False, "detected": "npm"}
    assert "Nothing is installed" in r.content[0]["text"]
    assert "planted" not in str(r.content) and "planted" not in str(r.structured)
    assert no_network == []
    assert "planted" not in repr(stack.calllog.records)


async def test_connect_setup_link_and_refusal(stack: Stack) -> None:
    setup = FakeConnect(ConnectOutcome("setup", "Mail needs setup.", link="/c/u_1/setup",
                                       service="mail_work"))
    r = await front(stack, connectors=setup).call(principal(), "connect",
                                                  {"service": "mail_work"},
                                                  protocol_version=PV)
    assert r.structured and r.structured["result"] == "setup"
    assert r.structured["link"] == "/c/u_1/setup"
    refused = FakeConnect(ConnectOutcome("refused", "Too many drafts this hour."))
    r = await front(stack, connectors=refused).call(principal(), "connect",
                                                    {"service": "x"}, protocol_version=PV)
    assert r.is_error and (r.structured or {})["error"] == "connect_refused"


async def test_connect_limits_and_guest(stack: Stack, no_network: list) -> None:
    svc = FakeConnect(ConnectOutcome("review", "ok", link="/x"))
    f = front(stack, connectors=svc)
    r = await f.call(principal(), "connect", {"service": "x" * 4001}, protocol_version=PV)
    assert r.is_error and (r.structured or {})["error"] == "bad_request"
    r = await f.call(guest(), "connect", {"service": "github"}, protocol_version=PV)
    assert r.is_error and (r.structured or {})["error"] == "not_available"
    assert svc.calls == [] and no_network == []


async def test_connect_without_connector_service_is_m1_fallback(stack: Stack,
                                                                no_network: list) -> None:
    f = front(stack)
    r = await f.call(principal(), "connect", {"service": "media"}, protocol_version=PV)
    assert r.structured == {"service": "media", "connected": True}
    r = await f.call(principal(), "connect", {"service": "https://mcp.example.com/x?k=s3cr3t"},
                     protocol_version=PV)
    assert r.structured == {"connected": False, "link": None}
    assert "s3cr3t" not in str(r.content)
    ro = read_only("compact")  # a hidden namespace is not reported as connected
    r = await f.call(ro, "connect", {"service": "media"}, protocol_version=PV)
    assert r.structured == {"connected": False, "link": None}
    assert no_network == []
