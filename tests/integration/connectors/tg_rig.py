"""Stand-ins for the orchestrator API and the bridge socket that run the real Telegram
connector in this process (``selfmcp_tg.server.build_server`` on ``selfmcp_tg.fake``).

A "runner" is started from the ``RunSpec`` the hub builds out of the approved manifest:
its argv goes through the connector's own argument parser and its ``secret_env`` is the
connector's environment, exactly as in a container. Only two things differ from the
manifest: the fake MTProto adapter and the fake Bot API address (the shipped manifest can
pass neither)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from mcp import Client
from selfmcp_tg import fake, fake_botapi
from selfmcp_tg import settings as tg_settings
from selfmcp_tg.server import build_server

from selfmcp_orchestrator.client import OrchestratorError
from selfmcp_orchestrator.models import InstallResult, RemoveResult, RunnerStatus


class Runner:
    """One connector process: its MCP server, a client session and its event buffer."""

    def __init__(self, spec: Any, token: str, world: fake.FakeWorld, state_dir: Path,
                 bot_api_base: str) -> None:
        self.spec, self.token = spec, token
        self.events: list[dict[str, Any]] = []
        argv = [a for a in spec.command[3:] if not a.startswith("--state-dir")]
        argv += [f"--state-dir={state_dir}", "--adapter=fake", "--fake-data=unused",
                 f"--bot-api-base={bot_api_base}"]
        self.settings = tg_settings.resolve(tg_settings.parse(argv), env=spec.secret_env)
        self.server = build_server(self.settings, fake.factory(world), watch=True,
                                   emit=self._emit)
        self.client: Client | None = None
        self._stop = asyncio.Event()
        self._up = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _emit(self, type: str, data: Any) -> None:
        self.events.append({"seq": len(self.events) + 1, "type": type, "data": dict(data),
                            "ts": 1.0})

    async def _main(self) -> None:
        async with Client(self.server) as client:
            self.client = client
            self._up.set()
            await self._stop.wait()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._main())
        await self._up.wait()

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task


class TgHost:
    """``OrchestratorAPI`` + ``BridgeAPI`` shapes over in-process runners."""

    def __init__(self, world: fake.FakeWorld, state_root: Path,
                 botapi: fake_botapi.FakeBotApi) -> None:
        self.world, self.state_root, self.botapi = world, state_root, botapi
        self.runners: dict[str, Runner] = {}
        self.by_token: dict[str, Runner] = {}
        self.calls: list[tuple[str, str]] = []
        self.specs: list[Any] = []
        self.n = 0

    # ---- orchestrator API
    def _status(self, r: Runner) -> RunnerStatus:
        return RunnerStatus(instance=r.spec.instance, connector=r.spec.connector,
                            mode=r.spec.mode, state="running",
                            socket=f"{r.spec.instance}/bridge.sock", app_token=r.token)

    async def _run(self, spec: Any) -> RunnerStatus:
        self.n += 1
        r = Runner(spec, f"tok{self.n}", self.world, self.state_root / spec.instance,
                   self.botapi.base)  # type: ignore[attr-defined]
        await r.start()
        self.runners[spec.instance] = self.by_token[r.token] = r
        self.specs.append(spec)
        return self._status(r)

    async def install(self, spec: Any) -> InstallResult:
        self.calls.append(("install", spec.connector))
        return InstallResult(id="i1", state="done", connector=spec.connector, kind=spec.kind,
                             artifact="ab" * 8, pin=f"local:{spec.source_sha256}")

    async def install_status(self, install_id: str, wait_s: float = 0) -> InstallResult:
        raise AssertionError("install already finished")

    async def start(self, spec: Any) -> RunnerStatus:
        self.calls.append(("start", spec.instance))
        if spec.instance in self.runners:  # the orchestrator's instance lock (ADR 0020 #8)
            raise OrchestratorError(409, "conflict", "already running")
        return await self._run(spec)

    async def ensure(self, spec: Any) -> RunnerStatus:
        cur = self.runners.get(spec.instance)
        if cur is not None:
            if cur.spec != spec:
                raise OrchestratorError(409, "conflict", "different spec")
            return self._status(cur)
        return await self._run(spec)

    async def restart(self, spec: Any) -> RunnerStatus:
        self.calls.append(("restart", spec.instance))
        await self._drop(spec.instance)
        return await self._run(spec)

    async def _drop(self, instance: str) -> Runner | None:
        r = self.runners.pop(instance, None)
        if r is not None:
            self.by_token.pop(r.token, None)
            await r.stop()
        return r

    async def stop(self, instance: str) -> RunnerStatus:
        self.calls.append(("stop", instance))
        r = await self._drop(instance)
        if r is None:
            raise OrchestratorError(404, "not_found", "no runner")
        return self._status(r)

    async def status(self, instance: str) -> RunnerStatus:
        if instance not in self.runners:
            raise OrchestratorError(404, "not_found", "no runner")
        return self._status(self.runners[instance])

    async def remove(self, instance: str) -> RemoveResult:
        await self._drop(instance)
        return RemoveResult(instance=instance, volumes=[
            {"volume": "cache", "trash": "trash/1/cache", "verified": True}])

    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        for instance in list(self.runners):
            await self._drop(instance)

    # ---- bridge API
    def _runner(self, token: str) -> Runner:
        r = self.by_token.get(token)
        if r is None or r.client is None:
            raise OSError(2, "No such file or directory")
        return r

    async def health(self, socket_rel: str, token: str) -> dict[str, Any]:
        self._runner(token)
        return {"ok": True}

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any:
        r = self._runner(token)
        assert r.client is not None
        method, mid = message.get("method", ""), message.get("id")
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": mid, "result": {"capabilities": {}}}
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            tools = (await r.client.list_tools()).tools
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                t.model_dump(by_alias=True, exclude_none=True) for t in tools]}}
        if method == "tools/call":
            p = message["params"]
            res = await r.client.call_tool(p["name"], p.get("arguments") or {})
            return {"jsonrpc": "2.0", "id": mid,
                    "result": res.model_dump(by_alias=True, exclude_none=True)}
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}}

    async def events(self, socket_rel: str, token: str, after: int = 0, wait_s: float = 20,
                     limit: int = 500) -> dict[str, Any]:
        evs = [e for e in self._runner(token).events if e["seq"] > after][:limit]
        if not evs:  # a long poll, shortened: never a busy loop for the hub's event pump
            await asyncio.sleep(min(wait_s, 0.05))
        return {"events": evs, "next": evs[-1]["seq"] if evs else after, "dropped": 0}

    async def secret_updates(self, socket_rel: str, token: str, after: int = 0,
                             wait_s: float = 0) -> dict[str, Any]:
        return {"updates": [], "next": after}
