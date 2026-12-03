"""Carried from M2b (PLAN M3, ADR 0039 #5, ADR 0044), connector side:

* questions from runner connectors: the hub reads the bridge's server-message stream and
  declares elicitation only while it does; a question is answered at once, never hangs;
* an upstream that fails after its question was filed gives the Inbox notice;
* the answer a client gave to a relayed question arrives as ``ctx.input_response``;
* the "new Inbox question" notification.
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from selfmcp_connectors_test_support import IMAGE, PASTE, FakeOrchestrator, manifest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.tools import InputResponse, ToolDef, ToolResult
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_orchestrator.bridge_client import PENDING_KEY, BridgeError
from selfmcp_server.connectors import notify
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.notify import TITLES
from selfmcp_server.connectors.provider import ConnectorInstanceProvider
from selfmcp_server.connectors.runner import (
    RunnerError,
    RunnerOrchestrator,
    RunnerTools,
    RunRecord,
)
from selfmcp_server.gateway.elicit_relay import (
    ElicitRelay,
    MemoryElicitStore,
    OwnerSession,
    current_session,
)

pytestmark = [pytest.mark.m3, pytest.mark.connectors]

CLI = OwnerSession("cli")
FORM = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
ASK = {"message": "Which folder should be searched?", "requestedSchema": FORM}
OWNER = principal(connection_id=uuid.uuid4())
IID = "u_mail"


# ------------------------------------------------------------------ a bridge with a child

class ChildBridge:
    """Bridge + connector stand-in. Tool ``ask`` sends ``elicitation/create`` on the
    server-message stream and answers the call with what it was told; ``ask_then_fail``
    answers a refusal to choose with a JSON-RPC error; ``echo`` just answers."""

    def __init__(self, *, stream: str = "ok") -> None:
        self.stream = stream  # ok | missing | refused
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.init_caps: list[dict[str, Any]] = []
        self.replies: dict[Any, asyncio.Future[dict[str, Any]]] = {}
        self.answers: list[dict[str, Any]] = []
        self.opened = 0
        self._ids = 0
        self.tagged = False  # report, like the real bridge, which requests were pending
        self.calls: list[Any] = []  # request ids of the tool calls seen

    async def health(self, socket_rel: str, token: str) -> dict[str, Any]:
        return {"child": "running"}

    @asynccontextmanager
    async def _stream(self, socket_rel: str, token: str
                      ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        if self.stream == "refused":
            raise BridgeError(404, "no server message stream")
        self.opened += 1

        async def messages() -> AsyncIterator[dict[str, Any]]:
            while True:
                msg = await self.queue.get()
                if msg is None:
                    return
                yield msg

        yield messages()

    def __getattr__(self, name: str) -> Any:
        if name == "server_messages" and self.stream != "missing":
            return self._stream
        raise AttributeError(name)

    async def ask_hub(self, method: str = "elicitation/create",
                      params: dict[str, Any] | None = None,
                      pending: list[Any] | None = None) -> dict[str, Any]:
        self._ids += 1
        mid = f"srv-{self._ids}"
        fut = self.replies[mid] = asyncio.get_running_loop().create_future()
        msg = {"jsonrpc": "2.0", "id": mid, "method": method,
               "params": ASK if params is None else params}
        if pending is not None:
            msg[PENDING_KEY] = pending
        await self.queue.put(msg)
        return await asyncio.wait_for(fut, 5)

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any:
        method = message.get("method")
        if method is None:  # the hub's reply to a request of the child
            self.answers.append(message)
            fut = self.replies.pop(message.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(message)
            return None
        if method == "initialize":
            self.init_caps.append(message["params"]["capabilities"])
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}}
        if method == "notifications/initialized":
            return None
        assert method == "tools/call", method
        name = message["params"]["name"]
        self.calls.append(message["id"])
        if name == "echo":
            return self._result(message, "echo")
        if name == "slow":
            await asyncio.sleep(0.2)
            return self._result(message, "slow done")
        got = (await self.ask_hub(pending=[message["id"]] if self.tagged else None)
               ).get("result", {})
        if got.get("action") == "accept":
            return self._result(message, f"searched {got['content']['folder']}")
        if name == "ask_then_fail":
            return {"jsonrpc": "2.0", "id": message["id"],
                    "error": {"code": -32000, "message": "the user did not answer"}}
        return self._result(message, f"upstream saw {got.get('action')}")

    @staticmethod
    def _result(message: dict[str, Any], text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": message["id"],
                "result": {"content": [{"type": "text", "text": text}]}}


def orchestrator(bridge: Any) -> RunnerOrchestrator:
    async def records(instance_id: str) -> RunRecord:
        return RunRecord(manifest={}, config={}, secrets={}, pin=None, run_mode="service")

    async def status(instance_id: str) -> Any:
        return SimpleNamespace(state="running", socket=f"{instance_id}/bridge.sock",
                               app_token="tok-" + instance_id)

    return RunnerOrchestrator(SimpleNamespace(status=status), bridge, records=records,
                              index=None, sources=None)  # type: ignore[arg-type]


def relay_for(clock: FrozenClock, key: Any) -> ElicitRelay:
    return ElicitRelay(MemoryElicitStore(), clock=clock, signer=key,
                       server_hosts=["hub.example.test"])


class Inst:
    id, title, trust = IID, "Work mail", "curated"


async def _call(orch: RunnerOrchestrator, relay: ElicitRelay, tool: str = "ask",
                args: dict[str, Any] | None = None, p: Any = OWNER) -> tuple[Any, ToolResult]:
    """One call the way ``ConnectorInstanceProvider`` + ``RunnerTools`` make it."""
    session = relay.session(Inst(), tool, args or {"q": "x"}, call_context(p, call_id="c1"))
    token = current_session.set(session)
    try:
        tools = RunnerTools(orch, IID, "mail", key=_no_key)
        result = await tools.call(tool, args or {"q": "x"}, session.ctx)
    finally:
        current_session.reset(token)
    return session, await session.finish(result)


async def _no_key() -> str:
    return "k"


# ------------------------------------------------------------------ the stream

@pytest.mark.parametrize(("stream", "caps"), [("ok", {"elicitation": {}}),
                                             ("missing", {}), ("refused", {})])
async def test_elicitation_is_declared_only_with_an_open_stream(stream: str,
                                                                caps: dict[str, Any]) -> None:
    bridge = ChildBridge(stream=stream)
    orch = orchestrator(bridge)
    try:
        r = await orch.call_tool(IID, "echo", {})
        assert r.content[0]["text"] == "echo"
        assert bridge.init_caps == [caps]
        assert bridge.opened == (1 if stream == "ok" else 0)
    finally:
        await orch.aclose()


async def test_runner_question_lands_in_the_inbox_and_the_answer_comes_on_retry(
        clock: FrozenClock, key: Any) -> None:
    bridge, relay = ChildBridge(), relay_for(clock, key)
    orch = orchestrator(bridge)
    try:
        _, out = await asyncio.wait_for(_call(orch, relay), 5)
        assert bridge.answers[-1]["result"] == {"action": "cancel"}
        assert out.structured is not None
        assert out.structured["status"] == "owner_input_required"
        [item] = await relay.items(pending_only=True)
        assert out.structured["inbox_items"] == [item.id]
        assert (item.instance_id, item.tool, item.mode) == (IID, "ask", "form")
        assert "Which folder" not in str(out.content)  # upstream text never reaches the model

        await relay.answer(item.id, {"folder": "Archive"}, session=CLI)
        _, out = await asyncio.wait_for(_call(orch, relay), 5)
        assert bridge.answers[-1]["result"] == {"action": "accept",
                                                "content": {"folder": "Archive"}}
        assert out.content[0]["text"] == "searched Archive"
        assert (await relay.get(item.id)).status == "delivered"
        assert bridge.init_caps == [{"elicitation": {}}]  # one child, initialized once
    finally:
        await orch.aclose()


async def test_guest_call_to_a_runner_files_nothing(clock: FrozenClock, key: Any) -> None:
    bridge, relay = ChildBridge(), relay_for(clock, key)
    orch = orchestrator(bridge)
    try:
        _, out = await _call(orch, relay, p=guest(connection_id=uuid.uuid4()))
        assert bridge.answers[-1]["result"] == {"action": "decline"}
        assert await relay.items(pending_only=True) == []
        assert "inbox_items" not in (out.structured or {})
    finally:
        await orch.aclose()


async def test_question_nobody_can_own_is_answered_at_once(clock: FrozenClock,
                                                           key: Any) -> None:
    bridge, relay = ChildBridge(), relay_for(clock, key)
    orch = orchestrator(bridge)
    try:
        await orch.call_tool(IID, "echo", {})  # child is up, no call in flight any more
        assert (await bridge.ask_hub())["result"] == {"action": "decline"}
        # a call without a relay session (reserved tools, CLI) cannot be asked either
        r = await asyncio.wait_for(orch.call_tool(IID, "ask", {}), 5)
        assert r.content[0]["text"] == "upstream saw decline"
        # two calls in flight: stdio does not say whose question it is
        slow = asyncio.create_task(orch.call_tool(IID, "slow", {}))
        await asyncio.sleep(0.05)
        _, out = await asyncio.wait_for(_call(orch, relay), 5)
        await slow
        assert out.content[0]["text"] == "upstream saw cancel"
        assert await relay.items() == [] and orch.unrouted_questions == 3
    finally:
        await orch.aclose()


async def test_question_goes_to_the_call_that_was_waiting_when_it_was_asked(
        clock: FrozenClock, key: Any) -> None:
    """With the bridge's "pending at that moment" ids a question is tied to its call by
    time of asking, not by who happens to be in flight when the hub reads it."""
    bridge, relay = ChildBridge(), relay_for(clock, key)
    bridge.tagged = True
    orch = orchestrator(bridge)
    try:
        # another call is in flight too: without the ids this would be "several" (cancel,
        # nothing filed); with them the question has one owner
        slow = asyncio.create_task(orch.call_tool(IID, "slow", {}))
        await asyncio.sleep(0.05)
        _, out = await asyncio.wait_for(_call(orch, relay), 5)
        await slow
        [item] = await relay.items(pending_only=True)
        assert out.structured is not None and out.structured["inbox_items"] == [item.id]
        assert item.tool == "ask"

        # a question left over from a call that is over, read while another call runs
        done = bridge.calls[-1]
        running = asyncio.create_task(_call(orch, relay, tool="slow", args={"q": "other"}))
        await asyncio.sleep(0.05)
        assert (await bridge.ask_hub(pending=[done]))["result"] == {"action": "decline"}
        # asked while two tool calls were waiting; ids of other requests do not count
        assert (await bridge.ask_hub(pending=[done, bridge.calls[-1]])
                )["result"] == {"action": "cancel"}
        assert (await bridge.ask_hub(pending=["i1", True, 10**9]))["result"] == {
            "action": "decline"}
        await running
        assert [i.id for i in await relay.items()] == [item.id]  # nothing else was filed
    finally:
        await orch.aclose()


async def test_stream_reader_does_not_keep_the_first_calls_context() -> None:
    bridge = ChildBridge()
    orch = orchestrator(bridge)
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker")
    marker.set("the first call")
    try:
        await orch.call_tool(IID, "echo", {})
        reader = orch._live[IID].reader
        assert reader is not None
        assert marker not in reader.get_context()
    finally:
        await orch.aclose()


async def test_other_requests_of_the_child_are_refused_and_junk_ignored() -> None:
    bridge = ChildBridge()
    orch = orchestrator(bridge)
    try:
        await orch.call_tool(IID, "echo", {})
        assert (await bridge.ask_hub("ping", {}))["result"] == {}
        got = await bridge.ask_hub("sampling/createMessage", {"messages": []})
        assert got["error"]["code"] == -32601
        got = await bridge.ask_hub("elicitation/create", params=[])  # type: ignore[arg-type]
        assert got["result"] == {"action": "decline"}
        for junk in ({"method": "notifications/tools/list_changed"}, {"id": True, "method": "x"},
                     {"id": 7}, {"id": [1], "method": "ping"}):
            await bridge.queue.put(junk)
        assert (await bridge.ask_hub("ping", {}))["result"] == {}  # still reading
        assert len(bridge.answers) == 4
    finally:
        await orch.aclose()


async def test_lost_stream_makes_the_next_call_initialize_again() -> None:
    import selfmcp_server.connectors.runner as runner_mod

    bridge = ChildBridge()
    orch = orchestrator(bridge)
    old = runner_mod.STREAM_RETRY_GAP_S
    runner_mod.STREAM_RETRY_GAP_S = 0.0
    try:
        await orch.call_tool(IID, "echo", {})
        bridge.stream = "refused"
        await bridge.queue.put(None)  # the bridge closes the stream
        for _ in range(200):
            if IID not in orch._live:
                break
            await asyncio.sleep(0.01)
        assert IID not in orch._live
        await orch.call_tool(IID, "echo", {})
        assert bridge.init_caps == [{"elicitation": {}}, {}]
    finally:
        runner_mod.STREAM_RETRY_GAP_S = old
        await orch.aclose()


# ------------------------------------------------------------------ the instance provider

class Asking:
    """Transport stand-in: asks through the session of the call, then behaves as told."""

    kind, id, namespace = "runner", IID, "mail"

    def __init__(self, then: str = "result") -> None:
        self.then = then
        self.calls = 0

    async def list_tools(self) -> list[ToolDef]:
        return [ToolDef("search", "s", {"type": "object"})]

    async def call(self, name: str, args: dict[str, Any], ctx: Any) -> ToolResult:
        self.calls += 1
        session = current_session.get()
        assert session is not None
        got = await session.on_elicit({"mode": "form", **ASK})
        if got["action"] == "accept":
            return ToolResult.text(f"searched {got['content']['folder']}")
        if self.then == "raise":
            raise RunnerError("the user did not answer")
        if self.then == "cancelled":
            raise asyncio.CancelledError
        return ToolResult.text(f"upstream saw {got['action']}", is_error=True)

    def on_tools_changed(self, cb: Any) -> None: ...


async def _provider(mod: ConnectorModule, relay: ElicitRelay, inner: Any, *,
                    origin: Any = IMAGE) -> ConnectorInstanceProvider:
    inst = await mod.registry.install(manifest("mail"), origin=origin)
    conn = await mod.registry.connector("mail")
    assert conn is not None
    return ConnectorInstanceProvider(mod.registry, inst, conn, inner,
                                     base_url="https://hub.example.test", relay=lambda: relay)


async def test_failure_after_a_filed_question_is_the_inbox_notice(
        mod: ConnectorModule, clock: FrozenClock, key: Any) -> None:
    relay = relay_for(clock, key)
    p = await _provider(mod, relay, Asking("raise"))
    out = await p.call("search", {"q": "x"}, call_context(OWNER, call_id="c1"))
    assert not out.is_error and out.structured is not None
    assert out.structured["status"] == "owner_input_required"
    [item] = await relay.items(pending_only=True)
    assert out.structured["inbox_items"] == [item.id]
    assert "did not answer" not in str(out.content)

    # a guest whose call dies the same way: no ids, nothing to answer
    g = await p.call("search", {"q": "x"}, call_context(guest(connection_id=uuid.uuid4()),
                                                        call_id="c2"))
    assert not g.is_error and "inbox_items" not in (g.structured or {})
    assert [i.id for i in await relay.items(pending_only=True)] == [item.id]


async def test_failure_without_a_question_and_cancellation_still_raise(
        mod: ConnectorModule, clock: FrozenClock, key: Any) -> None:
    relay = relay_for(clock, key)

    class Broken(Asking):
        async def call(self, name: str, args: dict[str, Any], ctx: Any) -> ToolResult:
            raise RunnerError("connector unreachable")

    p = await _provider(mod, relay, Broken())
    with pytest.raises(RunnerError):
        await p.call("search", {"q": "x"}, call_context(OWNER, call_id="c1"))
    p.inner = Asking("cancelled")
    with pytest.raises(asyncio.CancelledError):
        await p.call("search", {"q": "x"}, call_context(OWNER, call_id="c2"))
    assert len(await relay.items(pending_only=True)) == 1


async def test_client_answer_arrives_as_input_response(
        mod: ConnectorModule, clock: FrozenClock, key: Any) -> None:
    relay = relay_for(clock, key)
    inner = Asking()
    p = await _provider(mod, relay, inner)
    assert p.trust == "first_party"
    await relay.set_relay(p, True, session=CLI)

    def ctx(answer: InputResponse | None = None, who: Any = OWNER) -> Any:
        c = call_context(who, call_id="c_" + uuid.uuid4().hex)
        c.can_elicit, c.input_response = True, answer
        return c

    out = await p.call("search", {"q": "x"}, ctx())
    req = out.input_required
    assert req is not None and req.message == "Mail asks: Which folder should be searched?"

    # cancel at the client: notice, upstream not called again
    before = inner.calls
    out = await p.call("search", {"q": "x"}, ctx(InputResponse(req.request_state, "cancel")))
    assert out.input_required is None and inner.calls == before
    assert out.structured is not None and out.structured["inbox_items"] == [req.inbox_item]

    # someone else's state, and a state that is not ours
    for bad in (ctx(InputResponse(req.request_state, "accept", {"folder": "Inbox"}),
                    who=principal(connection_id=uuid.uuid4())),
                ctx(InputResponse("not-a-state", "accept", {"folder": "Inbox"}))):
        out = await p.call("search", {"q": "x"}, bad)
        assert out.is_error and out.structured is not None
        assert out.structured["error"]["code"] == "request_state_rejected"
    assert inner.calls == before

    out = await p.call("search", {"q": "x"},
                       ctx(InputResponse(req.request_state, "accept", {"folder": "Archive"})))
    assert out.content[0]["text"] == "searched Archive" and out.input_required is None

    # decline at the client reaches the upstream as decline
    out = await p.call("search", {"q": "y"}, ctx())
    req2 = out.input_required
    assert req2 is not None
    out = await p.call("search", {"q": "y"}, ctx(InputResponse(req2.request_state, "decline")))
    assert out.content[0]["text"] == "upstream saw decline"


async def test_community_instance_is_never_relayed_through_the_provider(
        mod: ConnectorModule, clock: FrozenClock, key: Any) -> None:
    relay = relay_for(clock, key)
    p = await _provider(mod, relay, Asking(), origin=PASTE)
    if p._inst.state not in ("ready", "running"):
        pytest.skip("pasted fixture instance is not serving in this registry")
    await relay.store.set_relay(p.id, True)
    c = call_context(OWNER, call_id="c1")
    c.can_elicit = True
    out = await p.call("search", {"q": "x"}, c)
    assert out.input_required is None
    assert out.structured is not None and out.structured["status"] == "owner_input_required"


# ------------------------------------------------------------------ notification

async def test_new_inbox_question_notification_carries_no_question(
        mod: ConnectorModule, orch: FakeOrchestrator, clock: FrozenClock) -> None:
    from mcp.server.mcpserver import MCPServer

    svc = notify.attach(mod, caller=orch, clock=clock)
    sink = await mod.registry.install(manifest("pager", provides=["notify"]), origin=IMAGE)
    srv = MCPServer("fx-sink", version="0.1.0")
    got: list[dict[str, Any]] = []

    @srv.tool(name="__notify", description="Reserved: notification from core.")
    def notify_tool(title: str, deep_link: str, preview: str | None = None) -> dict[str, Any]:
        got.append({"title": title, "deep_link": deep_link, "preview": preview})
        return {"ok": True}

    orch.servers[sink.id] = srv
    await svc.enable(sink.id, accept_warning=True, previews=True)
    rows = await svc.inbox_question(about="u_mail")
    assert [(d.sink, d.ok) for d in rows] == [("log", True), (sink.id, True)]
    assert got == [{"title": TITLES["inbox.question"],
                    "deep_link": "https://hub.example.test/panel/inbox", "preview": None}]
