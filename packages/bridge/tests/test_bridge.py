"""Bridge unit tests: real child process, real sockets, no Docker."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import httpx
import pytest

from selfmcp_bridge import Bridge, Config
from selfmcp_bridge.queues import CursorQueue, TokenBucket

FAKE = str(Path(__file__).parent / "fake_stdio_mcp.py")
APP_TOKEN = "app-token-for-tests"
CONN_TOKEN = "connector-token-for-tests"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
async def bridge():
    d = tempfile.mkdtemp(prefix="sb", dir="/tmp")  # AF_UNIX paths are short on macOS
    cfg = Config(socket_path=os.path.join(d, "b.sock"), app_token=APP_TOKEN,
                 loopback_port=free_port(), connector_token=CONN_TOKEN,
                 event_types=frozenset({"message.received"}),
                 output_slots=frozenset({"session"}), child_uid=None, bridge_uid=None,
                 call_timeout_s=5, argv=[sys.executable, FAKE])
    os.environ["SELFMCP_BRIDGE_APP_TOKEN"] = APP_TOKEN  # must not reach the child
    b = Bridge(cfg)
    t = threading.Thread(target=b.run, daemon=True)
    t.start()
    assert await asyncio.to_thread(b.ready.wait, 5)
    app = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=cfg.socket_path),
                            base_url="http://bridge",
                            headers={"Authorization": f"Bearer {APP_TOKEN}"})
    conn = httpx.AsyncClient(base_url=f"http://127.0.0.1:{cfg.loopback_port}",
                             headers={"Authorization": f"Bearer {CONN_TOKEN}"})
    yield b, app, conn
    await app.aclose()
    await conn.aclose()
    if b.proc and b.proc.poll() is None:
        b.proc.kill()
    await asyncio.to_thread(t.join, 5)
    os.environ.pop("SELFMCP_BRIDGE_APP_TOKEN", None)
    shutil.rmtree(d, ignore_errors=True)


def rpc(mid, method, params=None):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}


async def test_request_roundtrip_keeps_client_id(bridge):
    _, app, _ = bridge
    r = await app.post("/mcp", json=rpc(7, "initialize", {"protocolVersion": "2025-06-18"}))
    assert r.status_code == 200 and r.headers["mcp-session-id"]
    assert r.json()["id"] == 7 and r.json()["result"]["serverInfo"]["name"] == "fake"
    r = await app.post("/mcp", json=rpc("x", "tools/list"))
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["echo"]
    r = await app.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202


async def test_concurrent_calls_do_not_cross(bridge):
    _, app, _ = bridge
    calls = [app.post("/mcp", json=rpc(i, "tools/call", {"name": "echo",
                                                         "arguments": {"text": f"t{i}"}}))
             for i in range(20)]
    for i, r in enumerate(await asyncio.gather(*calls)):
        assert r.json()["id"] == i
        assert r.json()["result"]["content"][0]["text"] == f"t{i}"


async def test_app_token_required_and_not_given_to_child(bridge):
    _, app, _ = bridge
    r = await app.post("/mcp", json=rpc(1, "tools/list"), headers={"Authorization": "Bearer no"})
    assert r.status_code == 401
    r = await app.post("/mcp", json=rpc(2, "tools/call", {"name": "echo",
                                                          "arguments": {"text": "env"}}))
    names = json.loads(r.json()["result"]["content"][0]["text"])
    assert "SELFMCP_BRIDGE_APP_TOKEN" not in names
    assert "SELFMCP_BRIDGE_URL" in names


async def test_server_notifications_go_to_stream(bridge):
    b, app, _ = bridge
    await app.post("/mcp", json=rpc(1, "tools/call", {"name": "echo",
                                                      "arguments": {"text": "notify-first"}}))
    msg, waiting = await asyncio.to_thread(b.server_msgs.get, 2)
    assert waiting == [1]  # sent while request 1 was waiting for the child
    assert msg["method"] == "notifications/tools/list_changed"


async def test_garbage_from_child_is_counted_not_fatal(bridge):
    _b, app, _ = bridge
    r = await app.post("/mcp", json=rpc(1, "tools/call", {"name": "echo",
                                                          "arguments": {"text": "garbage"}}))
    assert r.json()["result"]["content"][0]["text"] == "garbage"
    h = (await app.get("/healthz")).json()
    assert h["rejected"]["child_not_json"] == 1
    assert h["rejected"]["child_unmatched_response"] == 1
    assert h["child"] == "running" and h["rss_kb"] > 0


async def test_emit_checks_type_size_and_rate(bridge):
    _b, app, conn = bridge
    assert (await conn.post("/emit", json={"type": "message.received",
                                           "data": {"preview": "hi"}})).status_code == 202
    assert (await conn.post("/emit", json={"type": "other", "data": {}})).status_code == 403
    assert (await conn.post("/emit", json={"type": "__notify", "data": {}})).status_code == 400
    big = {"type": "message.received", "data": {"p": "x" * (17 * 1024)}}
    assert (await conn.post("/emit", json=big)).status_code == 413
    huge = b'{"type":"message.received","data":{"p":"' + b"x" * (70 * 1024) + b'"}}'
    assert (await conn.post("/emit", content=huge)).status_code == 413
    no_auth = httpx.AsyncClient(base_url=str(conn.base_url))
    assert (await no_auth.post("/emit", json={"type": "message.received",
                                              "data": {}})).status_code == 401
    await no_auth.aclose()
    codes = [(await conn.post("/emit", json={"type": "message.received", "data": {"i": i}}))
             .status_code for i in range(150)]
    assert 429 in codes and codes.count(202) <= 120  # burst 100 + refill while looping
    r = (await app.get("/events", params={"after": 0})).json()
    assert r["events"][0]["data"] == {"preview": "hi"} and r["next"] >= 1
    assert all(e["type"] == "message.received" for e in r["events"])


async def test_events_long_poll(bridge):
    _, app, conn = bridge
    poll = asyncio.create_task(app.get("/events", params={"after": 0, "wait": 5}))
    await asyncio.sleep(0.2)
    await conn.post("/emit", json={"type": "message.received", "data": {"n": 1}})
    r = (await asyncio.wait_for(poll, 3)).json()
    assert [e["data"] for e in r["events"]] == [{"n": 1}]


async def test_secret_update_only_declared_slots(bridge):
    _, app, conn = bridge
    assert (await conn.post("/secret_update", json={"slot": "api_key",
                                                    "value": "v"})).status_code == 403
    assert (await conn.post("/secret_update", json={"slot": "session",
                                                    "value": "s1"})).status_code == 202
    r = (await app.get("/secret_updates")).json()
    assert r["updates"] == [{"seq": 1, "slot": "session", "value": "s1"}]


async def test_child_exit_fails_pending_and_ends_bridge(bridge):
    b, app, _ = bridge
    r = await app.post("/mcp", json=rpc(1, "exit"))
    assert r.json()["error"]["message"] == "connector exited"
    for _ in range(200):
        if b.exit_code is not None:
            break
        await asyncio.sleep(0.02)
    assert b.exit_code == 3


def test_cursor_queue_drops_oldest():
    q = CursorQueue(3)
    for i in range(5):
        q.put({"i": i})
    assert [x.payload["i"] for x in q.after(0, 10)] == [2, 3, 4]
    assert q.dropped == 2


def test_cursor_queue_byte_cap_bounds_memory():
    from selfmcp_bridge.core import EVENT_QUEUE_BYTES, EVENT_QUEUE_MAX

    q = CursorQueue(EVENT_QUEUE_MAX, EVENT_QUEUE_BYTES)
    pad = "x" * (16 * 1024 - 32)
    for i in range(400):  # ~6.4 MB offered while nobody polls
        q.put({"i": i, "pad": pad}, 16 * 1024)
    assert q.bytes <= EVENT_QUEUE_BYTES and q.seq == 400
    kept = q.after(0, 1000)
    assert q.dropped == 400 - len(kept) > 0 and kept[-1].payload["i"] == 399


def test_token_bucket():
    t = [0.0]
    b = TokenBucket(20, 100, clock=lambda: t[0])
    assert sum(b.take() for _ in range(150)) == 100
    t[0] += 1
    assert sum(b.take() for _ in range(50)) == 20


def test_config_from_env():
    cfg = Config.from_env(["node", "x.js"], {"SELFMCP_BRIDGE_EVENT_TYPES": "a, b",
                                             "SELFMCP_BRIDGE_CHILD_UID": "none",
                                             "SELFMCP_BRIDGE_LISTEN": "127.0.0.1:9000"})
    assert cfg.event_types == {"a", "b"} and cfg.child_uid is None
    assert cfg.loopback_port == 9000 and cfg.argv == ["node", "x.js"]


def test_bridge_imports_stdlib_only():
    import ast

    src = Path(__file__).parents[1] / "src" / "selfmcp_bridge"
    for py in src.glob("*.py"):
        for node in ast.walk(ast.parse(py.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                assert top in ("selfmcp_bridge", "__future__") or top in sys.stdlib_module_names, n
