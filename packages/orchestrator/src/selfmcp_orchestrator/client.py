"""App-side client of the orchestrator API (used by ``selfmcp_server.connectors``, WS-C3).

``OrchestratorAPI`` is the protocol WS-C3 codes against; ``OrchestratorClient`` speaks HTTP,
``selfmcp_orchestrator.testing.FakeOrchestrator`` is the in-memory fake with the same rules.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx

from selfmcp_orchestrator.models import (
    InstallResult,
    InstallSpec,
    RemoveResult,
    RunnerStatus,
    RunSpec,
    SandboxResult,
    SandboxSpec,
)


class OrchestratorError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class OrchestratorAPI(Protocol):
    async def install(self, spec: InstallSpec) -> InstallResult: ...
    async def install_status(self, install_id: str, wait_s: float = 0) -> InstallResult: ...
    async def drop_artifact(self, key: str) -> None: ...
    async def start(self, spec: RunSpec) -> RunnerStatus: ...
    async def ensure(self, spec: RunSpec) -> RunnerStatus: ...
    async def restart(self, spec: RunSpec) -> RunnerStatus: ...
    async def touch(self, instance: str) -> RunnerStatus: ...
    async def stop(self, instance: str) -> RunnerStatus: ...
    async def remove(self, instance: str) -> RemoveResult: ...
    async def status(self, instance: str) -> RunnerStatus: ...
    async def runners(self) -> list[RunnerStatus]: ...
    async def logs(self, instance: str, tail: int = 200) -> str: ...
    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None: ...
    async def sandbox(self, spec: SandboxSpec) -> SandboxResult: ...
    async def volume_usage(self, instance: str, name: str) -> int: ...
    async def clear_volume(self, instance: str, name: str) -> dict[str, Any]: ...


class OrchestratorClient:
    def __init__(self, base_url: str, token: str, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 timeout_s: float = 120.0) -> None:
        self._c = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=timeout_s,
                                    headers={"Authorization": f"Bearer {token}"})

    async def aclose(self) -> None:
        await self._c.aclose()

    async def _call(self, method: str, path: str, body: Any = None,
                    params: dict[str, Any] | None = None) -> Any:
        kw: dict[str, Any] = {"params": params}
        if body is not None:
            kw["content"] = body if isinstance(body, str | bytes) else None
            if not isinstance(body, str | bytes):
                kw["json"] = body
        r = await self._c.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                data = r.json()
            except ValueError:
                data = {}
            raise OrchestratorError(r.status_code, str(data.get("code", "error")),
                                    str(data.get("error", r.text))[:500])
        return None if r.status_code == 204 else r.json()

    async def install(self, spec: InstallSpec) -> InstallResult:
        return InstallResult.model_validate(
            await self._call("POST", "/installs", spec.model_dump_json()))

    async def install_status(self, install_id: str, wait_s: float = 0) -> InstallResult:
        return InstallResult.model_validate(
            await self._call("GET", f"/installs/{install_id}", params={"wait": wait_s}))

    async def drop_artifact(self, key: str) -> None:
        await self._call("DELETE", f"/artifacts/{key}")

    async def _spec(self, verb: str, spec: RunSpec) -> RunnerStatus:
        # secret_env is excluded from repr, not from the dump: it must reach the orchestrator.
        body = spec.model_dump_json()
        return RunnerStatus.model_validate(
            await self._call("POST", f"/runners/{spec.instance}/{verb}", body))

    async def start(self, spec: RunSpec) -> RunnerStatus:
        return await self._spec("start", spec)

    async def ensure(self, spec: RunSpec) -> RunnerStatus:
        return await self._spec("ensure", spec)

    async def restart(self, spec: RunSpec) -> RunnerStatus:
        return await self._spec("restart", spec)

    async def touch(self, instance: str) -> RunnerStatus:
        return RunnerStatus.model_validate(await self._call("POST", f"/runners/{instance}/touch"))

    async def stop(self, instance: str) -> RunnerStatus:
        return RunnerStatus.model_validate(await self._call("POST", f"/runners/{instance}/stop"))

    async def remove(self, instance: str) -> RemoveResult:
        return RemoveResult.model_validate(
            await self._call("POST", f"/runners/{instance}/remove"))

    async def status(self, instance: str) -> RunnerStatus:
        return RunnerStatus.model_validate(await self._call("GET", f"/runners/{instance}"))

    async def runners(self) -> list[RunnerStatus]:
        return [RunnerStatus.model_validate(x) for x in await self._call("GET", "/runners")]

    async def logs(self, instance: str, tail: int = 200) -> str:
        data = await self._call("GET", f"/runners/{instance}/logs", params={"tail": tail})
        return str(data["text"])

    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None:
        await self._call("POST", f"/runners/{instance}/scrub",
                         {"values": values, "ttl_s": ttl_s})

    async def sandbox(self, spec: SandboxSpec) -> SandboxResult:
        return SandboxResult.model_validate(
            await self._call("POST", "/sandbox", spec.model_dump_json()))

    async def volume_usage(self, instance: str, name: str) -> int:
        data = await self._call("GET", f"/runners/{instance}/volumes/{name}/usage")
        return int(data["bytes"])

    async def clear_volume(self, instance: str, name: str) -> dict[str, Any]:
        return dict(await self._call("POST", f"/runners/{instance}/volumes/{name}/clear"))
