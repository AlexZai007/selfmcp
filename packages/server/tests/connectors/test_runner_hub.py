"""F7: hub -> runner path (ADR 0032) against a fake orchestrator API and a fake bridge.

The real path (orchestrator container, bridge socket, runners) runs in ``make fakevps-e2e``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest
import selfmcp_connectors_test_support as S
import yaml

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_orchestrator.client import OrchestratorError
from selfmcp_orchestrator.models import InstallResult, RemoveResult, RunnerStatus
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.hub import add_remote, remote_manifest
from selfmcp_server.connectors.module import ConnectorModule, real_parse_manifest
from selfmcp_server.connectors.registry import ReviewChoices
from selfmcp_server.connectors.runner import (
    LocalSources,
    RunnerError,
    install_spec,
    local_pin,
    pack_dir,
)
from selfmcp_server.gateway.registry import GatewayRegistry
from selfmcp_server.gateway.settings import GatewaySettings
from selfmcp_server.gateway.store import MemoryGatewayStore

ECHO_DIR = S.FIXTURES / "echo-service"
BURST_DIR = S.FIXTURES / "event-burst"


class FakeAPI:
    """``OrchestratorAPI`` shape; records calls, one runner table."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.runners: dict[str, RunnerStatus] = {}
        self.specs: dict[str, Any] = {}
        self.n = 0
        self.scrubbed: dict[str, list[str]] = {}

    def _run(self, spec: Any) -> RunnerStatus:
        self.n += 1
        st = RunnerStatus(instance=spec.instance, connector=spec.connector, mode=spec.mode,
                          state="running", socket=f"{spec.instance}/bridge.sock",
                          app_token=f"tok{self.n}")
        self.runners[spec.instance] = st
        self.specs[spec.instance] = spec
        return st

    async def install(self, spec: Any) -> InstallResult:
        self.calls.append(("install", spec))
        pin = f"local:{spec.source_sha256}" if spec.kind == "local" else f"{spec.kind}:x"
        return InstallResult(id="i1", state="done", connector=spec.connector, kind=spec.kind,
                             artifact="ab" * 8, pin=pin)

    async def install_status(self, install_id: str, wait_s: float = 0) -> InstallResult:
        raise AssertionError("install already finished")

    async def start(self, spec: Any) -> RunnerStatus:
        self.calls.append(("start", spec.instance))
        if spec.instance in self.runners:
            raise OrchestratorError(409, "conflict", "already running")
        return self._run(spec)

    async def ensure(self, spec: Any) -> RunnerStatus:
        self.calls.append(("ensure", spec.instance))
        cur = self.runners.get(spec.instance)
        if cur is not None:
            if self.specs[spec.instance] != spec:
                raise OrchestratorError(409, "conflict", "different spec")
            return cur
        return self._run(spec)

    async def restart(self, spec: Any) -> RunnerStatus:
        self.calls.append(("restart", spec.instance))
        return self._run(spec)

    async def stop(self, instance: str) -> RunnerStatus:
        self.calls.append(("stop", instance))
        st = self.runners.pop(instance, None)
        if st is None:
            raise OrchestratorError(404, "not_found", "no runner")
        return st

    async def status(self, instance: str) -> RunnerStatus:
        if instance not in self.runners:
            raise OrchestratorError(404, "not_found", "no runner")
        return self.runners[instance]

    async def remove(self, instance: str) -> RemoveResult:
        self.calls.append(("remove", instance))
        self.runners.pop(instance, None)
        return RemoveResult(instance=instance, volumes=[
            {"volume": "v", "trash": "trash/1/v", "verified": True}])

    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None:
        self.scrubbed[instance] = list(values)


class FakeBridge:
    """Bridge socket stand-in: an MCP server with tools ``echo`` and ``__setup``."""

    def __init__(self) -> None:
        self.initialized: set[str] = set()
        self.log: list[tuple[str, str]] = []
        self.events_by_token: dict[str, list[dict[str, Any]]] = {}
        self.updates: list[dict[str, Any]] = []
        self.not_up_for = 2  # health checks that fail per fresh token (socket not there yet)
        self.health_calls: dict[str, int] = {}

    async def health(self, socket_rel: str, token: str) -> dict[str, Any]:
        n = self.health_calls[token] = self.health_calls.get(token, 0) + 1
        if n <= self.not_up_for:
            raise OSError(2, "No such file or directory")
        return {"ok": True}

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any:
        method = message.get("method", "")
        self.log.append((token, method))
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}}
        if method == "notifications/initialized":
            self.initialized.add(token)
            return None
        assert token in self.initialized, "call before initialize"
        assert self.health_calls.get(token, 0) > self.not_up_for, "call before socket is up"
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": [
                {"name": "echo", "description": "Echo", "inputSchema": {"type": "object"}},
                {"name": "__setup", "description": "x", "inputSchema": {"type": "object"}},
                {"description": "nameless, dropped"}]}}
        if method == "tools/call":
            p = message["params"]
            return {"jsonrpc": "2.0", "id": message["id"], "result": {
                "content": [{"type": "text", "text": f"{p['name']}:{p['arguments']}"}],
                "structuredContent": {"tool": p["name"]}}}
        return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"message": "nope"}}

    async def events(self, socket_rel: str, token: str, after: int = 0, wait_s: float = 20,
                     limit: int = 500) -> dict[str, Any]:
        evs = [e for e in self.events_by_token.get(token, []) if e["seq"] > after]
        return {"events": evs, "next": evs[-1]["seq"] if evs else after, "dropped": 0}

    async def secret_updates(self, socket_rel: str, token: str, after: int = 0,
                             wait_s: float = 0) -> dict[str, Any]:
        ups = [u for u in self.updates if u["seq"] > after]
        return {"updates": ups, "next": ups[-1]["seq"] if ups else after}


@pytest.fixture
def sources(tmp_path: Path) -> Path:
    root = tmp_path / "sources"
    for d in (ECHO_DIR, BURST_DIR):
        shutil.copytree(d, root / "connectors" / "_fixtures" / d.name,
                        ignore=shutil.ignore_patterns("__pycache__", ".venv"))
    return root


@pytest.fixture
def rig(tmp_path: Path, key: ServerKey, clock: FrozenClock, sources: Path
        ) -> tuple[ConnectorModule, FakeAPI, FakeBridge]:
    api, bridge = FakeAPI(), FakeBridge()
    mod = S.make_module(tmp_path, key, clock, None, runner_api=api, bridge_client=bridge,
                        sources_dir=sources, parse_manifest=real_parse_manifest())
    return mod, api, bridge


def _raw(d: Path) -> dict[str, Any]:
    return dict(yaml.safe_load((d / "selfmcp.connector.yaml").read_text()))


async def _install(mod: ConnectorModule, d: Path, **kw: Any) -> Any:
    raw = _raw(d)
    assert mod.parse_manifest is not None and mod.sources is not None
    origin = SourceOrigin(kind="upload", digest=local_pin(raw, mod.sources))
    return await mod.registry.install(mod.parse_manifest(raw), origin=origin,
                                      review=ReviewChoices(accept_effects=True), **kw)


# ---------------------------------------------------------------- install spec


def test_pack_dir_is_deterministic_and_skips_caches(tmp_path: Path) -> None:
    d = tmp_path / "src"
    (d / "pkg" / "__pycache__").mkdir(parents=True)
    (d / "pkg" / "a.py").write_text("x = 1\n")
    (d / "pkg" / "__pycache__" / "a.pyc").write_bytes(b"junk")
    (d / "tests").mkdir()
    (d / "tests" / "t.py").write_text("")
    one = pack_dir(d)
    (d / "pkg" / "a.py").touch()  # mtime changes, content does not
    assert pack_dir(d) == one
    with tarfile.open(fileobj=io.BytesIO(one)) as tar:
        assert tar.getnames() == ["pkg/a.py"]


def test_local_source_cannot_escape_the_sources_dir(tmp_path: Path) -> None:
    (tmp_path / "secret").mkdir()
    src = LocalSources(tmp_path / "sources")
    (tmp_path / "sources").mkdir()
    with pytest.raises(RunnerError, match=r"escapes|not on this server"):
        src.pack("../secret")
    with pytest.raises(RunnerError, match="SOURCES_DIR"):
        LocalSources(None).pack("x")


def test_install_spec_per_source_kind(sources: Path) -> None:
    ls = LocalSources(sources)
    raw = _raw(ECHO_DIR)
    spec = install_spec(raw, ls)
    data = base64.b64decode(spec["source_b64"])
    assert spec["kind"] == "local" and spec["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert local_pin(raw, ls) == f"local:{spec['source_sha256']}"
    npm = install_spec({"id": "n", "source": {"kind": "npm", "identifier": "pkg",
                                              "version": "1.0.0",
                                              "registry_base_url": "https://reg.test:4873/"}},
                       ls)
    assert npm["hosts"] == ["reg.test:4873"] and npm["allow_scripts"] is False
    oci = install_spec({"id": "o", "source": {"kind": "oci", "image": "r/x",
                                              "digest": "sha256:" + "a" * 64}}, ls)
    assert oci["image"] == "r/x@sha256:" + "a" * 64
    # build: dockerfile -> the fetch-only spec (the build needs connector.build, ADR 0057)
    df = install_spec({"id": "g", "source": {"kind": "git", "url": "https://h.test/r",
                                             "build": "dockerfile"}}, ls)
    assert df["build"] == "dockerfile" and "build_approval" not in df
    with pytest.raises(RunnerError, match="sha256"):
        install_spec({**raw, "source": {**raw["source"], "sha256": "0" * 64}}, ls)


# ---------------------------------------------------------------- adapter + hub


async def test_on_demand_instance_served_through_the_gateway(rig: Any) -> None:
    mod, api, bridge = rig
    inst = await _install(mod, ECHO_DIR)
    assert inst.state == "ready"
    assert [c[0] for c in api.calls] == ["install"]  # on-demand: nothing starts yet
    conn = await mod.registry.connector("fx-echo")
    assert conn.artifact_digest.startswith("local:")  # origin digest == install pin

    synced: list[str] = []

    async def sync(uid: str) -> None:
        synced.append(uid)

    mod.hub.sync = sync
    assert await mod.hub.reconcile() == [inst.id]
    assert await mod.hub.reconcile() == []  # nothing changed
    gw = GatewayRegistry(store=MemoryGatewayStore(), settings=GatewaySettings(),
                         catalog=lambda: None, events=lambda: None,  # type: ignore
                         secrets=lambda: None, builtins=lambda: [],
                         connectors=mod.hub.providers)
    p = gw.provider(inst.id)
    assert p is not None and p.kind == "connector"
    tools = await p.list_tools()
    assert [t.name for t in tools] == ["echo"]  # reserved and malformed tools dropped
    assert tools[0].effect == "read"
    assert ("ensure", inst.id) in api.calls
    await p.list_tools()
    assert sum(1 for t, m in bridge.log if m == "tools/list") == 1  # cached per pin
    r = await p.call("echo", {"text": "hi"}, call_context(principal()))
    assert not r.is_error and r.structured == {"tool": "echo"}
    assert [m for _, m in bridge.log].count("initialize") == 1
    # restarted runner (new bridge token) is initialised again
    api.runners.clear()
    await p.call("echo", {"text": "again"}, call_context(principal()))
    assert [m for _, m in bridge.log].count("initialize") == 2
    # new secrets after start -> different spec -> restart, not a second container
    await mod.secrets.bind_input(inst.id, "token", "tok-value-123")
    await p.call("echo", {}, call_context(principal()))
    assert ("restart", inst.id) in api.calls
    assert api.specs[inst.id].secret_env == {"FX_ECHO_TOKEN": "tok-value-123"}
    assert api.scrubbed[inst.id] == ["tok-value-123"]
    # remove: stop, volumes to trash (verified), provider lists nothing afterwards
    await mod.registry.remove(inst.id)
    assert ("remove", inst.id) in api.calls
    assert await p.list_tools() == []
    assert inst.id in synced


async def test_reserved_call_goes_through_the_bridge(rig: Any) -> None:
    mod, _api, _bridge = rig
    inst = await _install(mod, ECHO_DIR)
    assert await mod.runner.call_reserved(inst.id, "__setup", {}) == {"tool": "__setup"}


async def test_service_start_events_and_secret_updates(rig: Any) -> None:
    mod, api, bridge = rig
    inst = await _install(mod, BURST_DIR)
    assert inst.state == "running" and ("start", inst.id) in api.calls
    tok = api.runners[inst.id].app_token
    bridge.events_by_token[tok] = [
        {"seq": 1, "type": "burst.tick", "data": {"n": 1}, "ts": 1.0},
        {"seq": 2, "type": "burst.tick", "data": {"n": 2}, "ts": 1.0}]
    items, cursor = await mod.runner.poll(inst.id, None)
    assert [i["data"]["n"] for i in items] == [1, 2] and "seq" not in items[0]
    assert cursor and cursor.endswith(":2")
    assert (await mod.runner.poll(inst.id, cursor))[0] == []
    # a restarted bridge counts from 0: the old cursor must not hide its events
    await mod.runner.start(inst.id, run_mode="service")
    tok2 = api.runners[inst.id].app_token
    assert tok2 != tok
    bridge.events_by_token[tok2] = [{"seq": 1, "type": "burst.tick", "data": {"n": 9},
                                     "ts": 1.0}]
    items, _ = await mod.runner.poll(inst.id, cursor)
    assert [i["data"]["n"] for i in items] == [9]
    rep = await mod.bridge.poll_once(inst.id)  # through the lifecycle's re-validation
    assert rep.accepted >= 0
    # undeclared output slot from the bridge is refused by the lifecycle, nothing stored
    bridge.updates = [{"seq": 1, "slot": "nope", "value": "v"}]
    await mod.runner.drain_secret_updates(inst.id)
    assert await mod.secrets.bindings(inst.id) == {}


async def test_missing_artifact_is_an_error_not_a_crash(rig: Any) -> None:
    mod, _api, _bridge = rig
    inst = await _install(mod, ECHO_DIR)
    mod.runner.index.path.unlink()
    with pytest.raises(RunnerError, match="retry-install"):
        await mod.runner.run_spec(inst.id)


async def test_install_failure_holds_the_instance(rig: Any) -> None:
    mod, api, _bridge = rig

    async def broken(spec: Any) -> InstallResult:
        return InstallResult(id="i", state="error", connector=spec.connector, kind=spec.kind,
                             error="boom")

    api.install = broken
    inst = await _install(mod, ECHO_DIR)
    assert inst.state == "error" and "boom" in (inst.last_error or "")
    assert await mod.registry.hold(inst.id) is not None


# ---------------------------------------------------------------- add-remote alias


def test_remote_manifest_parses() -> None:
    m = remote_manifest("tools", "https://mcp.example.org/mcp", ["Authorization"],
                        effects={"read": ["get_*"]}, long_running=["slow"],
                        secret_slots={"login": ["/password"]})
    parsed = real_parse_manifest()(m)
    assert parsed.id == "remote-tools" and parsed.source.kind == "remote"


async def test_add_remote_alias_installs_a_connector(rig: Any) -> None:
    mod, api, _bridge = rig
    inst = await add_remote(mod.registry, mod.secrets, real_parse_manifest(), "tools",
                            "https://mcp.example.org/mcp", {"Authorization": "Bearer t-123"},
                            effects={"read": ["get_*"]})
    assert inst.state == "ready" and inst.connector_id == "remote-tools"
    assert await mod.secrets.resolve(inst.id, "header_1") == "Bearer t-123"
    conn = await mod.registry.connector("remote-tools")
    assert "Bearer t-123" not in str(conn.manifest_json)
    assert api.calls == []  # remote sources never touch the orchestrator
    await mod.hub.reconcile()
    p = next(p for p in mod.hub.providers() if p.id == inst.id)
    headers = await p.inner._headers()
    assert headers == {"Authorization": "Bearer t-123"}
    with pytest.raises(Exception, match="local or private"):
        await add_remote(mod.registry, mod.secrets, real_parse_manifest(), "lan",
                         "https://127.0.0.1/mcp", {})



def test_event_pump_and_hub_start_only_in_the_app_process() -> None:
    import asyncio

    from selfmcp_server.connectors import _start, _start_hub

    class Ctx:
        process = "worker"

    started: list[str] = []

    class Hub:
        def start(self) -> None:
            started.append("hub")

    class Mod:
        class bridge:
            @staticmethod
            def start() -> None:
                started.append("bridge")

    ctx = Ctx()
    asyncio.run(_start_hub(Hub(), ctx)())  # type: ignore[arg-type]
    asyncio.run(_start(Mod(), ctx)())  # type: ignore[arg-type]
    assert started == []
    ctx.process = "app"
    asyncio.run(_start_hub(Hub(), ctx)())  # type: ignore[arg-type]
    asyncio.run(_start(Mod(), ctx)())  # type: ignore[arg-type]
    assert started == ["hub", "bridge"]


def test_fresh_runner_waits_for_its_socket(rig: Any) -> None:
    import asyncio

    from selfmcp_server.connectors.runner import RunnerUnavailable

    mod, _api, bridge = rig
    orch = mod.runner
    assert orch is not None
    live = type("L", (), {"socket": "u_x", "token": "t-slow"})()
    bridge.not_up_for = 3
    asyncio.run(orch._wait_socket(live))
    assert bridge.health_calls["t-slow"] == 4
    orch.ready_timeout_s = 0.1
    bridge.not_up_for = 10_000
    live.token = "t-never"
    with pytest.raises(RunnerUnavailable, match="did not come up"):
        asyncio.run(orch._wait_socket(live))


# ---------------------------------------------------------------- final review (ADR 0033)


def _remote_mj(url: str, **extra: Any) -> dict[str, Any]:
    m = remote_manifest("tpl", url, [])
    m.update(extra)
    return m


async def test_templated_remote_host_is_checked_after_filling(rig: Any) -> None:
    """``https://{config.host}/mcp`` parses (the parser sees only the template), but a
    metadata or internal host filled in from config is never connected to."""
    mod, _api, _bridge = rig
    mj = _remote_mj("https://{config.host}/mcp", config={
        "type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]})
    manifest = real_parse_manifest()(mj)
    inst = await mod.registry.install(manifest, origin=SourceOrigin(kind="paste",
                                                                    channel="owner"),
                                      namespace="tpl", config={"host": "169.254.169.254"})
    await mod.hub.reconcile()
    assert inst.id not in [p.id for p in mod.hub.providers()]
    for bad in ("10.0.0.5", "localhost", "db", "metadata.internal", "0x7f.1",
                "kubernetes.default.svc"):
        await mod.registry.store.update_instance(inst.id, config={"host": bad})
        await mod.hub.reconcile()
        assert inst.id not in [p.id for p in mod.hub.providers()], bad
    await mod.registry.store.update_instance(inst.id, config={"host": "mcp.example.com"})
    await mod.hub.reconcile()
    p = next(p for p in mod.hub.providers() if p.id == inst.id)
    assert p.inner.rec.url == "https://mcp.example.com/mcp"


async def test_public_name_resolving_to_internal_address_is_refused() -> None:
    import httpx2

    from selfmcp_server.connectors.remote_net import PinnedTransport, RemoteHostDenied

    seen: list[httpx2.Request] = []

    async def inner_handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={})

    class Inner(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            return await inner_handler(request)

    answers = {"evil.example.com": ["10.0.0.7"], "mixed.example.com": ["93.184.215.14",
                                                                       "169.254.169.254"],
               "good.example.com": ["93.184.215.14"]}

    async def resolve(host: str, port: int) -> list[str]:
        return answers[host]

    t = PinnedTransport(resolver=resolve, inner=Inner())
    async with httpx2.AsyncClient(transport=t, trust_env=False) as c:
        for host in ("evil.example.com", "mixed.example.com"):
            with pytest.raises(RemoteHostDenied, match="non-public"):
                await c.get(f"https://{host}/mcp")
        with pytest.raises(RemoteHostDenied):
            await c.get("https://169.254.169.254/latest")
        with pytest.raises(RemoteHostDenied):
            await c.get("http://good.example.com/mcp")
        r = await c.get("https://good.example.com/mcp")
    assert r.status_code == 200 and len(seen) == 1
    req = seen[0]
    assert req.url.host == "93.184.215.14"  # connects to the pinned address
    assert req.headers["host"] == "good.example.com"  # name kept for Host and TLS SNI
    assert req.extensions["sni_hostname"] == "good.example.com"


async def test_hub_rebuilds_on_config_change_and_drops_removed(rig: Any) -> None:
    mod, _api, _bridge = rig
    mj = _remote_mj("https://{config.host}/mcp", config={
        "type": "object", "properties": {"host": {"type": "string"}}})
    inst = await mod.registry.install(real_parse_manifest()(mj),
                                      origin=SourceOrigin(kind="paste", channel="owner"),
                                      namespace="tpl", config={"host": "a.example.com"})
    synced: list[str] = []

    async def sync(uid: str) -> None:
        synced.append(uid)

    mod.hub.sync = sync
    await mod.hub.reconcile()
    p1 = next(p for p in mod.hub.providers() if p.id == inst.id)
    assert p1.inner.rec.url == "https://a.example.com/mcp"
    await mod.registry.store.update_instance(inst.id, config={"host": "b.example.com"})
    assert await mod.hub.reconcile() == [inst.id]  # re-listed after the rebuild
    p2 = next(p for p in mod.hub.providers() if p.id == inst.id)
    assert p2 is not p1 and p2.inner.rec.url == "https://b.example.com/mcp"
    await mod.registry.remove(inst.id)
    await mod.hub.reconcile()  # the removal is synced once ...
    assert synced.count(inst.id) >= 2
    await mod.hub.reconcile()  # ... then the provider is dropped for good
    assert inst.id not in [p.id for p in mod.hub.providers()]
    await mod.hub.reconcile()
    assert inst.id not in [p.id for p in mod.hub.providers()]


async def test_tools_call_is_not_retried_after_the_request_may_have_arrived(rig: Any) -> None:
    from selfmcp_orchestrator.bridge_client import BridgeError

    mod, _api, bridge = rig
    inst = await _install(mod, ECHO_DIR)
    orig = bridge.rpc
    calls: list[str] = []
    fail: dict[str, BaseException | None] = {"exc": None}

    async def flaky(socket_rel: str, token: str, message: dict[str, Any],
                    timeout_s: float | None = None) -> Any:
        if message.get("method") in ("tools/call", "tools/list") and fail["exc"] is not None:
            calls.append(message["method"])
            exc, fail["exc"] = fail["exc"], None
            raise exc
        return await orig(socket_rel, token, message, timeout_s)

    bridge.rpc = flaky
    import httpx

    # lost reply (connection reset after send): tools/call fails, never runs twice
    for exc in (httpx.ReadError("reset"), BridgeError(502, "child crashed")):
        calls.clear()
        fail["exc"] = exc
        with pytest.raises(RunnerError):
            await mod.runner.call_tool(inst.id, "echo", {})
        assert calls == ["tools/call"]
    # never reached the connector: retried once
    for exc in (httpx.ConnectError("refused"), BridgeError(401, "old token"),
                BridgeError(503, "connector is not running"), FileNotFoundError(2, "gone")):
        calls.clear()
        fail["exc"] = exc
        r = await mod.runner.call_tool(inst.id, "echo", {})
        assert not r.is_error and calls == ["tools/call"]
    # idempotent methods are retried after any failure
    fail["exc"] = httpx.ReadError("reset")
    calls.clear()
    assert "echo" in [t.name for t in await mod.runner.list_tools(inst.id)]
    assert calls == ["tools/list"]
