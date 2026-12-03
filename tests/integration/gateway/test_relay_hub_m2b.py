"""WS-Relay on the wired stack (PLAN M2b, ADR 0020 #20, ADR 0036, ADR 0039): a remote
connector instance behind the real connectors module, hub, gateway dispatcher and the
process-wide relay. The upstream asks a form question during a tool call; the question
lands in the Inbox, the model gets a core-written notice, and the owner's answer reaches
the upstream only when the same call is made again."""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx2
import mcp_types as types
import pytest
import uvicorn
from mcp.server.mcpserver import Context, MCPServer

from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore, call_context, principal
from selfmcp_server.app import build_context
from selfmcp_server.connectors import ConnectorsSettings, get_module, make_register
from selfmcp_server.connectors.hub import add_remote
from selfmcp_server.gateway.elicit_relay import OwnerSession, RelayNotAllowed, get_relay

pytestmark = [pytest.mark.m2b, pytest.mark.gateway, pytest.mark.integration]

ASK = "Which folder should be searched?"
SCHEMA = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
CLI = OwnerSession("cli")


def upstream() -> MCPServer:
    srv = MCPServer("asking-upstream")

    @srv.tool()
    async def search(query: str, ctx: Context) -> Any:
        got: Any = (ctx.input_responses or {}).get("q")
        if got is None:
            return types.InputRequiredResult(request_state="s1", input_requests={
                "q": types.ElicitRequest(params=types.ElicitRequestFormParams(
                    message=ASK, requested_schema=SCHEMA))})
        if got.action != "accept":
            return f"upstream saw {got.action}"
        return f"{query} in {got.content['folder']}"

    return srv


@pytest.fixture(scope="module")
def upstream_port() -> Iterator[int]:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(upstream().streamable_http_app(), host="127.0.0.1",
                                           port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "upstream fixture did not start"
        time.sleep(0.02)
    yield port
    server.should_exit = True
    thread.join(timeout=10)


class ToLoopback(httpx2.AsyncBaseTransport):
    """Stands in for ``PinnedTransport``: the instance's public https URL is served by the
    fixture on loopback (the SSRF guard itself is covered by the connectors unit tests)."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.inner = httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        request.headers["host"] = f"127.0.0.1:{self.port}"
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


@pytest.fixture
async def stack(settings: Settings, monkeypatch: pytest.MonkeyPatch,
                upstream_port: int) -> AsyncIterator[Any]:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")

    def catalog(ctx: Any) -> None:
        ctx.provide("catalog", FakeCatalogStore())

    ctx = build_context(settings, modules=[
        catalog, make_register(settings=ConnectorsSettings(store="memory")),
        "selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway"])
    mod = get_module(ctx)
    assert mod.hub is not None
    mod.hub.pinned = lambda: ToLoopback(upstream_port)
    for hook in ctx.startup:
        await hook()
    try:
        yield ctx
    finally:
        for hook in reversed(ctx.shutdown):
            await hook()


async def test_upstream_question_goes_to_the_inbox_through_the_hub(stack: Any) -> None:
    ctx = stack
    mod = get_module(ctx)
    inst = await add_remote(mod.registry, mod.secrets, mod.parse_manifest, "ask",
                            "https://ask.example.com/mcp", {}, effects={"read": ["*"]})
    assert inst.trust == "community"
    await mod.hub.reconcile()
    relay = get_relay(ctx)
    owner = principal(connection_id=uuid.uuid4())
    dispatch = ctx.services.dispatcher.dispatch

    async def call(p: Any, query: str) -> Any:
        return await dispatch("ask__search", {"query": query},
                              call_context(p, call_id="c_" + uuid.uuid4().hex))

    out = await call(owner, "invoices")
    assert out.status == "ok" and not out.result.is_error, out.result
    assert out.result.structured["status"] == "owner_input_required"
    assert ASK not in json.dumps([out.result.content, out.result.structured])
    [qid] = out.result.structured["inbox_items"]
    item = await relay.get(qid)
    assert (item.status, item.instance_id, item.trust, item.asked_by) == (
        "pending", inst.id, "community", "owner")
    assert item.view()["question"].endswith(f"asks: {ASK}")

    # never relayed to the AI client for a community instance, toggle or not
    view = next(p for p in mod.hub.providers() if p.id == inst.id)
    with pytest.raises(RelayNotAllowed):
        await relay.set_relay(view, True, session=CLI)
    await relay.store.set_relay(inst.id, True)
    assert await relay.relay_request(item, view, owner,
                                     {"elicitation": {"form": {}, "url": {}}}) is None

    # a guest's call files nothing the owner could answer, and gets no ids
    guest = await call(principal(kind="guest", connection_id=uuid.uuid4()), "invoices")
    if guest.status == "ok":  # where guests may call it at all
        assert "inbox_items" not in (guest.result.structured or {})
    assert [i.id for i in await relay.items(pending_only=True)] == [qid]

    # the owner answers on the server; the same call, made again, finishes
    await relay.answer(qid, {"folder": "Archive"}, session=CLI)
    other = await call(owner, "payroll")  # other arguments: a new question, not the answer
    assert other.result.structured["status"] == "owner_input_required"
    out = await call(owner, "invoices")
    assert out.status == "ok" and out.result.content[0]["text"] == "invoices in Archive"
    done = await relay.get(qid)
    assert done.status == "delivered" and done.answer is None
