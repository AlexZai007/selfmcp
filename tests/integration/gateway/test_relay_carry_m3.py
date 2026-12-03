"""Carried from M2b on the wired stack (PLAN M3, ADR 0039 #5, ADR 0044): a curated remote
instance behind the real connectors module, hub, gateway dispatcher and process-wide relay.

* relay to the calling AI client: with the owner toggle on and a client that can be asked,
  the call's result carries ``input_required``; the retry with ``input_response`` hands the
  answer to the upstream; a ``community`` instance never gets it;
* an upstream that fails after its question was filed gives the Inbox notice, and its
  circuit breaker does not count the failure.
"""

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

from selfmcp_core.contracts.tools import InputRequest, InputResponse, ToolResult
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore, call_context, principal
from selfmcp_server.app import build_context
from selfmcp_server.connectors import ConnectorsSettings, get_module, make_register
from selfmcp_server.connectors.hub import add_remote
from selfmcp_server.gateway.elicit_relay import OwnerSession, get_relay

pytestmark = [pytest.mark.m3, pytest.mark.gateway, pytest.mark.integration]

ASK = "Which folder should be searched?"
SCHEMA = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
CLI = OwnerSession("cli")


def _ask() -> types.InputRequiredResult:
    return types.InputRequiredResult(request_state="s1", input_requests={
        "q": types.ElicitRequest(params=types.ElicitRequestFormParams(
            message=ASK, requested_schema=SCHEMA))})


def upstream() -> MCPServer:
    srv = MCPServer("asking-upstream")

    @srv.tool()
    async def search(query: str, ctx: Context) -> Any:
        got: Any = (ctx.input_responses or {}).get("q")
        if got is None:
            return _ask()
        if got.action != "accept":
            return f"upstream saw {got.action}"
        return f"{query} in {got.content['folder']}"

    @srv.tool()
    async def stubborn(query: str, ctx: Context) -> Any:
        """Never takes "no choice made" for an answer: the client gives up with an error."""
        return _ask()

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
    fixture on loopback."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.inner = httpx2.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        request.headers["host"] = f"127.0.0.1:{self.port}"
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


@pytest.fixture(params=["curated", "community"])
async def stack(request: pytest.FixtureRequest, settings: Settings,
                monkeypatch: pytest.MonkeyPatch, upstream_port: int) -> AsyncIterator[Any]:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    trust = request.param

    def catalog(ctx: Any) -> None:
        ctx.provide("catalog", FakeCatalogStore())

    ctx = build_context(settings, modules=[
        catalog, make_register(settings=ConnectorsSettings(store="memory"),
                               derive_trust=lambda origin: trust),
        "selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway"])
    mod = get_module(ctx)
    assert mod.hub is not None
    mod.hub.pinned = lambda: ToLoopback(upstream_port)
    for hook in ctx.startup:
        await hook()
    try:
        yield ctx, trust
    finally:
        for hook in reversed(ctx.shutdown):
            await hook()


async def _instance(ctx: Any) -> Any:
    mod = get_module(ctx)
    inst = await add_remote(mod.registry, mod.secrets, mod.parse_manifest, "ask",
                            "https://ask.example.com/mcp", {}, effects={"read": ["*"]})
    await mod.hub.reconcile()
    return inst, next(p for p in mod.hub.providers() if p.id == inst.id)


def _ctx(p: Any, *, can_elicit: bool = True, answer: InputResponse | None = None) -> Any:
    c = call_context(p, call_id="c_" + uuid.uuid4().hex)
    c.can_elicit, c.input_response = can_elicit, answer
    return c


async def test_dispatcher_keeps_the_question_and_drops_it_when_too_large(stack: Any) -> None:
    """``finalize`` rebuilds every result: the question must survive it (else no client is
    ever asked), stay signed as it was, and go when the notice itself is replaced."""
    ctx, _ = stack
    # pending "new Inbox question" notifications are sent out at shutdown
    assert "_drain_at_shutdown" in [getattr(h, "__name__", "") for h in ctx.shutdown]
    d = ctx.services.dispatcher
    ask = InputRequest(mode="form", message="[ask] Which year?", request_state="st.sig",
                       schema={"type": "object", "properties": {"year": {"type": "integer"}}},
                       inbox_item="q_1")
    kept = d.finalize(ToolResult(content=[{"type": "text", "text": "in the Inbox"}],
                                 input_required=ask))
    assert kept.input_required == ask
    big = d.finalize(ToolResult(content=[{"type": "text",
                                          "text": "x" * (d.max_result_bytes + 1)}],
                                input_required=ask))
    assert big.structured["too_large"] is True
    assert big.input_required is None


async def test_question_is_relayed_to_the_client_only_when_policy_allows(stack: Any) -> None:
    ctx, trust = stack
    inst, view = await _instance(ctx)
    assert inst.trust == trust
    relay = get_relay(ctx)
    owner = principal(connection_id=uuid.uuid4())
    dispatch = ctx.services.dispatcher.dispatch
    args = {"query": "invoices"}

    # toggle off (the default): Inbox only, whatever the trust
    out = await dispatch("ask__search", args, _ctx(owner))
    assert out.result.structured["status"] == "owner_input_required"
    assert out.result.input_required is None
    [qid] = out.result.structured["inbox_items"]

    if trust == "community":
        await relay.store.set_relay(inst.id, True)  # a forced row changes nothing
        out = await dispatch("ask__search", args, _ctx(owner))
        assert out.result.input_required is None
        assert out.result.structured["inbox_items"] == [qid]
        return

    await relay.set_relay(view, True, session=CLI)
    # a client that cannot be asked, and a guest, still get the notice only
    out = await dispatch("ask__search", args, _ctx(owner, can_elicit=False))
    assert out.result.input_required is None
    out = await dispatch("ask__search", args, _ctx(owner))
    req = out.result.input_required
    assert req is not None and req.mode == "form" and req.inbox_item == qid
    assert req.message == f"{inst.title} asks: {ASK}" and req.schema == SCHEMA
    # the model channel still holds only the core-written notice
    assert ASK not in json.dumps([out.result.content, out.result.structured])
    assert out.status == "ok" and not out.result.is_error

    # the answer of another connection is refused and nothing is handed over
    other = principal(connection_id=uuid.uuid4())
    bad = await dispatch("ask__search", args, _ctx(other, answer=InputResponse(
        req.request_state, "accept", {"folder": "Archive"})))
    assert bad.result.is_error
    assert bad.result.structured["error"]["code"] == "request_state_rejected"
    assert (await relay.get(qid)).status == "pending"

    # "no choice made" at the client: the question keeps waiting, the client is not
    # asked again in a loop and the upstream is not called
    out = await dispatch("ask__search", args, _ctx(owner, answer=InputResponse(
        req.request_state, "cancel")))
    assert out.result.structured == {"status": "owner_input_required", "instance": inst.id,
                                     "inbox_items": [qid]}
    assert out.result.input_required is None

    # an answer outside the form is refused
    out = await dispatch("ask__search", args, _ctx(owner, answer=InputResponse(
        req.request_state, "accept", {"folder": "Elsewhere"})))
    assert out.result.is_error and out.result.structured["error"]["code"] == "invalid_answer"

    # the owner's answer from the client reaches the upstream on this retry
    out = await dispatch("ask__search", args, _ctx(owner, answer=InputResponse(
        req.request_state, "accept", {"folder": "Archive"})))
    assert out.result.content[0]["text"] == "invoices in Archive", out.result
    done = await relay.get(qid)
    assert (done.status, done.answered_via, done.answer) == ("delivered", "client", None)


async def test_upstream_failure_after_a_filed_question_is_the_inbox_notice(stack: Any) -> None:
    ctx, _ = stack
    inst, view = await _instance(ctx)
    relay = get_relay(ctx)
    owner = principal(connection_id=uuid.uuid4())
    dispatch = ctx.services.dispatcher.dispatch
    breaker = view.inner.breaker
    for _ in range(breaker.threshold + 2):
        out = await dispatch("ask__stubborn", {"query": "x"}, _ctx(owner, can_elicit=False))
        assert out.status == "ok" and not out.result.is_error, out.result
        assert out.result.structured["status"] == "owner_input_required"
    [item] = await relay.items(pending_only=True)
    assert out.result.structured["inbox_items"] == [item.id]
    assert (breaker.state, breaker.consecutive) == ("closed", 0)
    health = {h.upstream_id: h for h in await ctx.services.upstreams.health()}
    assert health[inst.id].last_error is None

    # a guest's call that dies the same way gets the plain "waiting for its owner" text
    guest = await dispatch("ask__stubborn", {"query": "x"},
                           _ctx(principal(kind="guest", connection_id=uuid.uuid4())))
    if guest.status == "ok":
        assert "inbox_items" not in (guest.result.structured or {})
    assert breaker.state == "closed"
