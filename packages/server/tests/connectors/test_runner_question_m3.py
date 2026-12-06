"""A question from a runner connector over the real bridge (PLAN M3 "Carried from M2b",
ADR 0044): real child process, real ``selfmcp_bridge.Bridge`` on a Unix socket, the real
``BridgeClient`` stream reader, ``RunnerOrchestrator`` and the relay. No Docker."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

if sys.platform == "win32":  # the bridge is a Unix-socket daemon (Linux containers only)
    pytest.skip("Unix sockets: the bridge never runs on Windows", allow_module_level=True)

from selfmcp_bridge import Bridge, Config
from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_orchestrator.bridge_client import PENDING_KEY, BridgeClient, BridgeError
from selfmcp_server.connectors.provider import ConnectorInstanceProvider
from selfmcp_server.connectors.runner import RunnerOrchestrator, RunnerTools, RunRecord
from selfmcp_server.gateway.elicit_relay import ElicitRelay, MemoryElicitStore, OwnerSession

pytestmark = [pytest.mark.m3, pytest.mark.connectors, pytest.mark.timeout(60)]

CHILD = str(Path(__file__).with_name("asking_stdio_mcp.py"))
SOCK = "inst/bridge.sock"
OWNER = principal(connection_id=uuid.uuid4())


SDK_CHILD = """
from mcp.server.mcpserver import MCPServer
s = MCPServer("twice")
@s.tool()
def echo(text: str) -> str:
    return text
s.run("stdio")
"""


@pytest.fixture
async def bridge(request: pytest.FixtureRequest) -> AsyncIterator[tuple[str, Config]]:
    d = tempfile.mkdtemp(prefix="sq", dir="/tmp")  # short path: Unix socket name limit
    os.makedirs(f"{d}/inst")
    argv = [sys.executable, CHILD]
    if getattr(request, "param", None) == "sdk":
        await asyncio.to_thread(Path(f"{d}/child.py").write_text, SDK_CHILD, "utf-8")
        argv = [sys.executable, f"{d}/child.py"]
    cfg = Config(socket_path=f"{d}/{SOCK}", app_token=uuid.uuid4().hex * 2, loopback_port=0,
                 connector_token="c", child_uid=None, bridge_uid=None, call_timeout_s=10,
                 argv=argv)
    b = Bridge(cfg)
    t = threading.Thread(target=b.run, daemon=True)
    t.start()
    try:
        assert await asyncio.to_thread(b.ready.wait, 5)
        yield d, cfg
    finally:
        if b.proc:
            b.proc.kill()
        await asyncio.to_thread(t.join, 5)
        shutil.rmtree(d, ignore_errors=True)


def _orch(sockets_dir: str, cfg: Config, client: Any = None) -> RunnerOrchestrator:
    async def records(instance_id: str) -> RunRecord:
        return RunRecord(manifest={}, config={}, secrets={}, pin=None, run_mode="service")

    async def status(instance_id: str) -> Any:
        return SimpleNamespace(state="running", socket=SOCK, app_token=cfg.app_token)

    return RunnerOrchestrator(SimpleNamespace(status=status),
                              client or BridgeClient(sockets_dir), records=records,
                              index=None, sources=None,  # type: ignore[arg-type]
                              call_timeout_s=10)


class _Registry:
    """The three lookups ``ConnectorInstanceProvider.call`` makes."""

    def __init__(self) -> None:
        self.inst = SimpleNamespace(id="u_mail", ns="mail", title="Work mail", state="running",
                                    connector_id="mail")
        self.conn = SimpleNamespace(id="mail", source_kind="local", trust="community")

    async def instance(self, iid: str) -> Any:
        return self.inst

    async def connector(self, cid: str) -> Any:
        return self.conn


async def _key() -> str:
    return "k"


async def test_runner_question_through_the_real_bridge(bridge: Any, key: Any,
                                                       clock: FrozenClock) -> None:
    d, cfg = bridge
    orch = _orch(d, cfg)
    relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=key)
    reg = _Registry()
    p = ConnectorInstanceProvider(reg, reg.inst, reg.conn,  # type: ignore[arg-type]
                                  RunnerTools(orch, "u_mail", "mail", _key),
                                  base_url="https://hub.example.test", relay=lambda: relay)
    try:
        # The child asks, is told "cancel" at once and fails the call; the caller gets the
        # Inbox notice well inside the bridge's call timeout.
        out = await asyncio.wait_for(
            p.call("ask", {"q": "x"}, call_context(OWNER, call_id="c1")), 5)
        assert not out.is_error and out.structured is not None, out
        assert out.structured["status"] == "owner_input_required"
        [item] = await relay.items(pending_only=True)
        assert out.structured["inbox_items"] == [item.id]
        assert item.message == "Which folder should be searched?"
        assert "folder" not in str(out.content)

        await relay.answer(item.id, {"folder": "Archive"}, session=OwnerSession("cli"))
        out = await asyncio.wait_for(
            p.call("ask", {"q": "x"}, call_context(OWNER, call_id="c2")), 5)
        assert out.content[0]["text"] == "searched Archive"
        assert (await relay.get(item.id)).status == "delivered"
    finally:
        await orch.aclose()


async def test_without_a_stream_reader_the_child_is_told_it_cannot_ask(bridge: Any) -> None:
    """The M2b behaviour stays for a bridge client that cannot read the stream: no
    elicitation is declared, so the connector answers at once instead of hanging."""
    d, cfg = bridge
    real = BridgeClient(d)
    old = SimpleNamespace(rpc=real.rpc, health=real.health, events=real.events,
                          secret_updates=real.secret_updates)
    orch = _orch(d, cfg, old)
    r = await asyncio.wait_for(orch.call_tool("u_mail", "ask", {}), 5)
    assert r.is_error and r.content[0]["text"] == "cannot ask"


async def test_stream_needs_the_app_token_and_skips_keepalives(bridge: Any) -> None:
    d, cfg = bridge
    bc = BridgeClient(d)
    with pytest.raises(BridgeError) as e:
        async with bc.server_messages(SOCK, "wrong-token"):
            pass
    assert e.value.status == 401
    async with bc.server_messages(SOCK, cfg.app_token) as messages:
        await bc.rpc(SOCK, cfg.app_token, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                            "params": {"capabilities": {"elicitation": {}}}})
        call = asyncio.create_task(bc.call_tool(SOCK, cfg.app_token, "ask", {}))
        msg = await asyncio.wait_for(anext(messages), 5)
        assert msg["method"] == "elicitation/create" and msg["id"] == "q1"
        await bc.rpc(SOCK, cfg.app_token, {"jsonrpc": "2.0", "id": "q1", "result": {
            "action": "accept", "content": {"folder": "Inbox"}}})
        res = await asyncio.wait_for(call, 5)
        assert res["result"]["content"][0]["text"] == "searched Inbox"


INIT = {"jsonrpc": "2.0", "id": "i1", "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {"elicitation": {}},
                   "clientInfo": {"name": "t", "version": "0"}}}


async def test_question_after_a_reconnect_reaches_the_new_stream(bridge: Any) -> None:
    """A reader that went away must not take the next question with it: the bridge keeps
    one stream, so a question asked right after a reconnect arrives on the new one (it
    used to race with the old stream's thread for up to 15 s and could be lost, leaving
    the call to hang until the bridge timeout)."""
    d, cfg = bridge
    bc = BridgeClient(d)
    await bc.rpc(SOCK, cfg.app_token, INIT)
    for _ in range(6):  # six abandoned readers
        async with bc.server_messages(SOCK, cfg.app_token):
            pass
    async with bc.server_messages(SOCK, cfg.app_token) as messages:
        call = asyncio.create_task(bc.call_tool(SOCK, cfg.app_token, "ask", {},
                                                request_id=41))
        msg = await asyncio.wait_for(anext(messages), 5)
        assert msg["method"] == "elicitation/create"
        assert msg[PENDING_KEY] == [41]  # asked while request 41 was waiting
        await bc.rpc(SOCK, cfg.app_token, {"jsonrpc": "2.0", "id": msg["id"], "result": {
            "action": "accept", "content": {"folder": "Inbox"}}})
        res = await asyncio.wait_for(call, 5)
        assert res["result"]["content"][0]["text"] == "searched Inbox"


async def test_unanswered_question_is_sent_again_on_a_new_stream(bridge: Any) -> None:
    d, cfg = bridge
    bc = BridgeClient(d)
    await bc.rpc(SOCK, cfg.app_token, INIT)
    async with bc.server_messages(SOCK, cfg.app_token) as first:
        call = asyncio.create_task(bc.call_tool(SOCK, cfg.app_token, "ask", {},
                                                request_id=7))
        msg = await asyncio.wait_for(anext(first), 5)
        async with bc.server_messages(SOCK, cfg.app_token) as second:
            again = await asyncio.wait_for(anext(second), 5)  # read, never answered
            assert again == msg and again[PENDING_KEY] == [7]
            await bc.rpc(SOCK, cfg.app_token, {"jsonrpc": "2.0", "id": msg["id"],
                                                "result": {"action": "decline"}})
            res = await asyncio.wait_for(call, 5)
            assert res["error"]["message"] == "user said decline"
        # the first stream was ended by the second one
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(first), 5)
    async with bc.server_messages(SOCK, cfg.app_token) as third:  # answered: not again
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(third), 0.5)


async def test_reconnecting_orchestrator_still_gets_the_question(bridge: Any, key: Any,
                                                                 clock: FrozenClock) -> None:
    """The hub's own reconnect path: the child is forgotten (as after a bridge error), the
    next call opens a second stream and initializes again; the question must be filed."""
    d, cfg = bridge
    orch = _orch(d, cfg)
    relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=key)
    reg = _Registry()
    p = ConnectorInstanceProvider(reg, reg.inst, reg.conn,  # type: ignore[arg-type]
                                  RunnerTools(orch, "u_mail", "mail", _key),
                                  base_url="https://hub.example.test", relay=lambda: relay)
    try:
        await orch.list_tools("u_mail")  # first stream, first initialize
        for n in range(3):
            orch._forget("u_mail")
            out = await asyncio.wait_for(
                p.call("ask", {"q": str(n)}, call_context(OWNER, call_id=f"c{n}")), 5)
            assert out.structured is not None, out
            assert out.structured["status"] == "owner_input_required"
        assert len(await relay.items(pending_only=True)) == 3
        assert orch.unrouted_questions == 0
    finally:
        await orch.aclose()


@pytest.mark.parametrize("bridge", ["sdk"], indirect=True)
async def test_sdk_child_accepts_a_second_initialize(bridge: Any) -> None:
    """After a lost stream the same child is initialized again (ADR 0044 #4): a server
    built on the Python SDK answers it and keeps serving."""
    d, cfg = bridge
    orch = _orch(d, cfg)
    try:
        r = await asyncio.wait_for(orch.call_tool("u_mail", "echo", {"text": "a"}), 20)
        assert r.content[0]["text"] == "a"
        orch._forget("u_mail")
        r = await asyncio.wait_for(orch.call_tool("u_mail", "echo", {"text": "b"}), 20)
        assert r.content[0]["text"] == "b"
    finally:
        await orch.aclose()
