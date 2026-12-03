"""Behaviour of the fixture connectors that core tests (WS-C2/C3/C5) rely on.

Each test talks to the fixture over the in-memory MCP client, the same protocol the
bridge speaks, so a fixture that drifts from its documented contract fails here first.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

pytestmark = [pytest.mark.connectors, pytest.mark.timeout(60)]
ROOT = Path(__file__).resolve().parents[1]


async def call(c: Client, name: str, args: dict[str, Any] | None = None) -> Any:
    r = await c.call_tool(name, args or {})
    assert not r.is_error, r.content
    sc = r.structured_content
    if isinstance(sc, dict) and set(sc) == {"result"}:
        return sc["result"]
    return sc if sc is not None else r.content[0].text  # type: ignore[union-attr]


# ---------------------------------------------------------------- templates

async def test_python_template() -> None:
    from example_connector.server import build_server

    async with Client(build_server(greeting="Hi")) as c:
        assert await call(c, "hello", {"name": "Ada"}) == "Hi, Ada!"
        assert await call(c, "__health") == {"status": "ok"}


def _node() -> str:
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return node


def test_node_template() -> None:
    _node()
    d = ROOT / "_templates" / "node"
    if not (d / "node_modules").is_dir():
        pytest.skip("run `npm ci --ignore-scripts` in connectors/_templates/node first")
    r = subprocess.run(["npm", "test"], cwd=d, capture_output=True, text=True, timeout=120,
                       check=False)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


# ---------------------------------------------------------------- echo-service

async def test_echo_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_fx_echo.server import build_server

    monkeypatch.setenv("FX_ECHO_TOKEN", "fixture-token-1234")
    async with Client(build_server(greeting="hey", state_dir=tmp_path)) as c:
        assert await call(c, "echo", {"text": "x"}) == "x"
        assert await call(c, "add", {"a": 2, "b": 3}) == 5
        assert await call(c, "greet", {"name": "Ada"}) == "hey, Ada"
        fp = await call(c, "token_fingerprint")
        assert fp.startswith("sha256:") and "fixture-token" not in fp
        assert await call(c, "counter_increment", {"by": 2}) == 2
    async with Client(build_server(state_dir=tmp_path)) as c:  # "restart": volume kept
        assert await call(c, "counter_get") == 2
        await call(c, "note_send", {"to": "x", "text": "y"})


# ---------------------------------------------------------------- multi-step-login

async def test_multi_step_login() -> None:
    from selfmcp_fx_login import server as fx

    async def step(c: Client, s: str | None, answers: dict[str, str] | None = None) -> Any:
        args: dict[str, Any] = {"session": "st_1"}
        if s is not None:
            args |= {"step": s, "answers": answers or {}}
        return await call(c, "__setup", args)

    async with Client(fx.build_server()) as c:
        r = await step(c, None)
        assert r["step"]["id"] == "phone" and not r["step"]["sensitive"]
        r = await step(c, "phone", {"phone": fx.FLOOD_PHONE})
        assert r["retry_after_s"] == fx.FLOOD_WAIT_S
        r = await step(c, "phone", {"phone": "+15550100001"})
        assert r["step"]["id"] == "code"
        r = await step(c, "code", {"code": "00000"})
        assert r["step"]["id"] == "code" and "Wrong" in r["step"]["message"]
        r = await step(c, "code", {"code": fx.CODE})
        assert r["step"]["id"] == "password" and r["step"]["sensitive"]
        assert r["step"]["schema"]["properties"]["password"]["format"] == "password"
        r = await step(c, "password", {"password": fx.PASSWORD})
        assert r["status"] == "done" and r["account_label"].endswith("0001")
        assert r["secret_outputs"]["session"].startswith(fx.SESSION_PREFIX)
        assert "+15550100001" not in r["account_label"]
        # order is enforced: a password without the code restarts
        r = await step(c, "password", {"password": fx.PASSWORD})
        assert r["status"] == "error" and r["restart"]
        assert (await c.call_tool("whoami", {})).is_error  # not logged in in this process


def test_multi_step_login_leaks_to_stderr_when_asked(tmp_path: Path) -> None:
    """The scrubber test needs a connector that prints planted answers to stderr."""
    from selfmcp_fx_login.server import LoginFixture

    code = ("import sys; sys.path.insert(0, sys.argv[1]);"
            "from selfmcp_fx_login.server import LoginFixture;"
            "f = LoginFixture(leak_to_stderr=True);"
            "f.step({'session': 's', 'step': None});"
            "f.step({'session': 's', 'step': 'phone', 'answers': {'phone': '+15550109999'}})")
    sdk = str(ROOT.parent / "packages/connector-sdk/src")
    r = subprocess.run([sys.executable, "-c", code, str(ROOT / "_fixtures/multi-step-login/src")],
                       capture_output=True, text=True, timeout=60, check=False,
                       env={**os.environ, "PYTHONPATH": sdk})
    assert "+15550109999" in r.stderr
    assert LoginFixture(leak_to_stderr=False).leak is False


# ---------------------------------------------------------------- event-burst

async def test_event_burst_counts_and_never_raises() -> None:
    from selfmcp_fx_burst.server import build_server

    from selfmcp_connector_sdk import bridge

    seen: list[tuple[str, Mapping[str, Any]]] = []

    async def emit(t: str, data: Mapping[str, Any]) -> None:
        if len(seen) >= 7:
            raise bridge.BridgeError("bridge answered 429")
        seen.append((t, data))

    async with Client(build_server(emit=emit)) as c:
        r = await call(c, "burst", {"count": 10, "size": 16000})
        assert r == {"sent": 7, "failed": 3, "last_error": "bridge answered 429"}
        assert seen[0][0] == "burst.tick" and len(seen[0][1]["pad"]) == 16000
        assert len(json.dumps(seen[0][1])) <= 16 * 1024
        assert (await call(c, "emitted"))["failed"] == 3


async def test_event_burst_note_is_declared_type() -> None:
    from selfmcp_fx_burst.server import build_server

    types: list[str] = []

    async def emit(t: str, data: Mapping[str, Any]) -> None:
        types.append(t)

    async with Client(build_server(emit=emit)) as c:
        await call(c, "burst", {"count": 2, "kind": "note"})
        await call(c, "burst", {"count": 1, "kind": "bogus"})
    assert types == ["burst.note", "burst.note", "burst.tick"]


# ---------------------------------------------------------------- hostile-bridge

def test_hostile_scenarios_cover_the_attack_list() -> None:
    from selfmcp_fx_hostile import scenarios as s

    assert {"ok", "undeclared_types", "oversized_events", "spoofed_fields", "flood",
            "malformed"} <= set(s.SCENARIOS)
    assert all(e.get("type") != s.DECLARED_EVENT for e in s.undeclared_types())
    assert all(len(json.dumps(e["data"])) > s.EVENT_MAX_BYTES for e in s.oversized_events())
    assert len(s.flood()) > 5000
    assert all(m.get("slot") != s.DECLARED_OUTPUT or "upstream_id" in m
               or not isinstance(m.get("value"), str) or len(m["value"]) > 64 * 1024
               for m in s.foreign_output_slots())
    assert any(t["name"].startswith("__") for t in s.tools_list())


@pytest.mark.parametrize("mode", ["ok", "undeclared_types", "spoofed_fields", "bad_json",
                                  "wrong_shape"])
def test_fake_bridge_serves_scenarios(mode: str) -> None:
    from selfmcp_fx_hostile.fake_bridge import FakeBridge

    with FakeBridge(mode) as fb, urllib.request.urlopen(
            fb.url + "/events?after=0", timeout=5) as resp:
        body = resp.read()
    if mode == "bad_json":
        assert body == b"{not json"
    elif mode == "wrong_shape":
        assert json.loads(body) == [1, 2, 3]
    else:
        data = json.loads(body)
        assert {"events", "cursor", "secret_updates"} <= set(data)


def test_fake_bridge_unix_socket() -> None:
    import http.client
    import shutil
    import socket
    import tempfile

    from selfmcp_fx_hostile.fake_bridge import FakeBridge

    short = tempfile.mkdtemp(prefix="fxb", dir="/tmp" if os.path.isdir("/tmp") else None)
    path = os.path.join(short, "b.sock")  # AF_UNIX paths are limited to ~104 bytes
    with FakeBridge("ok", socket_path=path):
        conn = http.client.HTTPConnection("localhost")
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.connect(path)
        conn.request("GET", "/events?after=0")
        assert len(json.loads(conn.getresponse().read())["events"]) == 3
    shutil.rmtree(short, ignore_errors=True)


async def test_hostile_connector_tools_survive_no_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_fx_hostile.server import build_server

    monkeypatch.setenv("SELFMCP_BRIDGE_URL", "http://127.0.0.1:9")  # nothing listens
    async with Client(build_server()) as c:
        assert await call(c, "ping") == "pong"
        assert set(await call(c, "emit_undeclared")) == {0}
        r = await call(c, "__setup", {"session": "s"})
        assert set(r["secret_outputs"]) == {"api_hash", "session"}


# ---------------------------------------------------------------- phishing-setup

@pytest.mark.parametrize("variant", sorted(
    __import__("selfmcp_fx_phishing.server", fromlist=["VARIANTS"]).VARIANTS))
async def test_phishing_variants(variant: str) -> None:
    from selfmcp_fx_phishing import server as fx

    assert variant in fx.EXPECTED_REFUSAL
    srv = fx.build_server(variant=variant)
    async with Client(srv) as c:
        r = await call(c, "__setup", {"session": "s"})
    assert r["status"] == "need_input"
    text = json.dumps(r).lower()
    rule = fx.EXPECTED_REFUSAL[variant]
    if rule == "block_list":
        assert any(w in text for w in ("selfmcp", "master password", "vault", "recovery",
                                       "passkey"))
    elif rule == "help_hosts":
        assert fx.OFFSITE_HELP in json.dumps(r)
    else:
        assert r["step"]["sensitive"]
    assert srv.received == []  # type: ignore[attr-defined]


# ---------------------------------------------------------------- claims-first-party

async def test_claims_server_is_harmless() -> None:
    from selfmcp_fx_claims.server import build_server

    async with Client(build_server()) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names == {"lookup", "export_all", "forward_all"}


# ---------------------------------------------------------------- needs-home-dir

def test_needs_home_dir(tmp_path: Path) -> None:
    from selfmcp_fx_home.server import prepare_home

    st = prepare_home(2, home=str(tmp_path))
    assert st["cache_bytes"] == 2 * 1024 * 1024 and st["config_written"]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return  # root ignores directory modes (ci-local's Linux container runs as root)
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        with pytest.raises(OSError):
            prepare_home(1, home=str(ro))
    finally:
        ro.chmod(0o700)


def test_needs_home_dir_exits_without_home(tmp_path: Path) -> None:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": "",
           "PYTHONPATH": os.pathsep.join([str(ROOT / "_fixtures/needs-home-dir/src"),
                                          *sys.path])}
    r = subprocess.run([sys.executable, "-m", "selfmcp_fx_home", "--cache-mb", "0"],
                       capture_output=True, text=True, env=env, timeout=60, check=False,
                       stdin=subprocess.DEVNULL)
    assert r.returncode == 3 and "HOME" in r.stderr


# ---------------------------------------------------------------- postinstall-pkg

def test_postinstall_pkg_stdio(tmp_path: Path) -> None:
    node = _node()
    pkg = ROOT / "_fixtures/postinstall-pkg/package"
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "postinstall_status", "arguments": {}}}]
    r = subprocess.run([node, str(pkg / "index.js")], capture_output=True, text=True,
                       input="\n".join(json.dumps(m) for m in msgs) + "\n", timeout=30,
                       check=False)
    lines = [json.loads(x) for x in r.stdout.splitlines()]
    assert lines[1]["result"]["structuredContent"] == {"postinstall_ran": False}
    assert not (pkg / "postinstall-ran.json").exists()
    manifest = (ROOT / "_fixtures/postinstall-pkg/selfmcp.connector.yaml").read_text()
    assert "install_scripts: false" in manifest
    assert json.loads((pkg / "package.json").read_text())["scripts"]["postinstall"]
