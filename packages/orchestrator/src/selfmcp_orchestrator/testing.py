"""In-memory Docker and orchestrator fakes for tests (this package and WS-C3).

``FakeDocker`` implements the subset of ``Docker`` the engine uses, including what the volume
helper and the install container would do, so ``fake_orchestrator()`` runs the real engine
(locks, budget, backoff, idle stop, trash-then-remove) without a daemon.
"""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import itertools
import json
import tarfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from selfmcp_orchestrator.config import Settings
from selfmcp_orchestrator.docker import DockerError, tar_of
from selfmcp_orchestrator.engine import OrchError, Orchestrator
from selfmcp_orchestrator.models import (
    InstallResult,
    InstallSpec,
    RemoveResult,
    RunnerStatus,
    RunSpec,
    SandboxResult,
    SandboxSpec,
)
from selfmcp_orchestrator.scrub import ValueScrubber


def _match(labels: Mapping[str, str], want: Mapping[str, str | None]) -> bool:
    return all(k in labels and (v is None or labels[k] == v) for k, v in want.items())


@dataclass
class FakeContainer:
    id: str
    name: str
    body: dict[str, Any]
    running: bool = False
    exit_code: int = 0
    logs: bytes = b""
    networks: dict[str, str] = field(default_factory=dict)  # name -> ip


@dataclass
class FakeDocker:
    api: tuple[int, int] = (1, 45)
    engine_version: str = "27.0.0-fake"
    install_result: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
    # M4 (ADR 0057): what a sandbox run exits with + prints, and what a build container
    # produces (exit code; labels of the image it "loads").
    sandbox_result: tuple[int, bytes] = (0, b"1 passed\n")
    build_exit: int = 0
    build_labels: dict[str, str] = field(
        default_factory=lambda: {"io.selfmcp.runner-base": "python"})

    def __post_init__(self) -> None:
        self.containers_: dict[str, FakeContainer] = {}
        self.networks_: dict[str, dict[str, Any]] = {}
        self.volumes_: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, bytes]] = {}  # volume -> relpath -> content
        self.images: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, Any]] = []
        self.created: dict[str, dict[str, Any]] = {}  # container name -> create body
        self.fail_verify = False
        self._ids = itertools.count(1)
        self._ip = itertools.count(2)

    # -------------------------------------------------- basics
    async def negotiate(self) -> tuple[int, int]:
        return self.api

    @property
    def supports_subpath(self) -> bool:
        return self.api >= (1, 45)

    async def aclose(self) -> None:
        return None

    def _c(self, ref: str) -> FakeContainer | None:
        if ref in self.containers_:
            return self.containers_[ref]
        return next((c for c in self.containers_.values() if c.name == ref), None)

    # -------------------------------------------------- images
    async def image_inspect(self, ref: str) -> dict[str, Any] | None:
        return self.images.get(ref)

    async def image_pull(self, ref: str) -> None:
        self.calls.append(("pull", ref))
        repo = ref.split("@")[0]
        head, _, last = repo.rpartition("/")
        repo = f"{head}/{last.split(':')[0]}"
        digest = ref.split("@")[1] if "@" in ref else \
            "sha256:" + hashlib.sha256(ref.encode()).hexdigest()
        info = {"RepoDigests": [f"{repo}@{digest}"],
                "Config": {"Labels": {"io.selfmcp.runner-base": "python"}}}
        self.images[ref] = info
        self.images[f"{repo}@{digest}"] = info

    # -------------------------------------------------- containers
    async def containers(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        return [{"Id": c.id, "Names": ["/" + c.name], "Labels": c.body.get("Labels", {}),
                 "State": "running" if c.running else "exited"}
                for c in self.containers_.values() if _match(c.body.get("Labels", {}), labels)]

    async def create(self, name: str, body: Mapping[str, Any]) -> str:
        if self._c(name):
            raise DockerError(409, f"name {name} in use")
        net = body.get("HostConfig", {}).get("NetworkMode", "default")
        if net not in ("none", "default") and net not in self.networks_:
            raise DockerError(404, f"network {net} not found")
        cid = f"c{next(self._ids):04d}"
        c = FakeContainer(cid, name, json.loads(json.dumps(body)))
        if body.get("Labels", {}).get("selfmcp.role") == "build":
            c.exit_code = self.build_exit
            c.logs = b"#1 [internal] load build definition\n"
        if net not in ("none", "default"):
            self._attach(net, c)
        self.containers_[cid] = c
        self.created[name] = dict(body)
        self.calls.append(("create", name))
        return cid

    def _attach(self, net: str, c: FakeContainer) -> None:
        n = self.networks_[net]
        sub = n.get("IPAM", {}).get("Config", [{}])[0].get("Subnet")
        if sub:
            hosts = list(itertools.islice(ipaddress.ip_network(sub).hosts(), 2, 14))
            ip = str(hosts[len(n["members"]) % len(hosts)])
        else:
            ip = f"172.31.0.{next(self._ip)}"
        c.networks[net] = ip
        n["members"].add(c.id)

    async def put_archive(self, cid: str, path: str, tar: bytes) -> None:
        c = self._c(cid)
        assert c
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            c.body["_archive"] = {m.name: (t.extractfile(m) or io.BytesIO()).read()
                                  for m in t.getmembers()}

    async def start(self, cid: str) -> None:
        c = self._c(cid)
        if c is None:
            raise DockerError(404, "no such container")
        c.running = True
        self.calls.append(("start", c.name))

    async def stop(self, cid: str, timeout_s: int) -> None:
        c = self._c(cid)
        if c:
            c.running, c.exit_code = False, 143
        self.calls.append(("stop", cid))

    async def kill(self, cid: str) -> None:
        c = self._c(cid)
        if c:
            c.running, c.exit_code = False, 137

    async def wait(self, cid: str, timeout_s: float) -> int:
        c = self._c(cid)
        return c.exit_code if c else 0

    async def remove(self, cid: str, *, force: bool = True) -> None:
        c = self._c(cid)
        if c:
            for n in c.networks:
                self.networks_.get(n, {"members": set()})["members"].discard(c.id)
            del self.containers_[c.id]
            self.calls.append(("remove", c.name))

    async def inspect(self, cid: str) -> dict[str, Any] | None:
        c = self._c(cid)
        if c is None:
            return None
        return {"Id": c.id, "Name": "/" + c.name, "Config": {"Env": c.body.get("Env", []),
                                                             "Labels": c.body.get("Labels")},
                "HostConfig": c.body.get("HostConfig", {}),
                "State": {"Running": c.running, "ExitCode": c.exit_code},
                "NetworkSettings": {"Networks": {n: {"IPAddress": ip}
                                                 for n, ip in c.networks.items()}}}

    async def logs(self, cid: str, tail: int = 200) -> tuple[bytes, bytes]:
        c = self._c(cid)
        return (c.logs, b"") if c else (b"", b"")

    async def stats(self, cid: str) -> dict[str, Any]:
        return {"memory_stats": {"usage": 20 << 20, "limit": 160 << 20,
                                 "stats": {"inactive_file": 0}}, "pids_stats": {"current": 3}}

    def crash(self, cid: str, code: int = 1, logs: bytes = b"") -> None:
        c = self._c(cid)
        assert c
        c.running, c.exit_code, c.logs = False, code, c.logs + logs

    async def run_to_end(self, name: str, body: Mapping[str, Any], timeout_s: float, *,
                         archive: tuple[str, bytes] | None = None) -> tuple[int, bytes, bytes]:
        cid = await self.create(name, body)
        if archive:
            await self.put_archive(cid, *archive)
        c = self.containers_[cid]
        try:
            role = body.get("Labels", {}).get("selfmcp.role")
            if role == "helper":
                return self._helper(c)
            if role == "sandbox":
                code, out = self.sandbox_result
                return code, out, b""
            if role == "install":
                spec = json.loads(c.body.get("_archive", {}).get("src/spec.json", b"{}"))
                code, res = (self.install_result or _default_install)(spec)
                return code, ("SELFMCP_INSTALL_RESULT " + json.dumps(res) + "\n").encode(), b""
            return 0, b"", b""
        finally:
            await self.remove(cid)

    async def archive_to_file(self, cid: str, path: str, dest: str, *,
                              max_bytes: int) -> None:
        c = self._c(cid)
        assert c is not None
        self.calls.append(("archive", path))
        inner = tar_of({"manifest.json": json.dumps(
            [{"RepoTags": [c.body["Cmd"][-1]]}]).encode()})
        with open(dest, "wb") as fh:  # noqa: ASYNC230  (test fake, tiny file)
            fh.write(tar_of({path.rsplit("/", 1)[-1]: inner}))

    async def image_load(self, tar_path: str) -> str:
        with open(tar_path, "rb") as fh:  # noqa: ASYNC230  (test fake, tiny file)
            digest = hashlib.sha256(fh.read()).hexdigest()
        image_id = "sha256:" + digest
        self.images[image_id] = {"Id": image_id,
                                 "Config": {"Labels": dict(self.build_labels)}}
        self.calls.append(("load", image_id))
        return image_id

    async def image_remove(self, ref: str) -> None:
        self.calls.append(("rmi", ref))
        self.images.pop(ref, None)

    def _mounts(self, c: FakeContainer) -> dict[str, str]:
        return {m["Target"]: m["Source"] for m in c.body["HostConfig"].get("Mounts", [])}

    def _helper(self, c: FakeContainer) -> tuple[int, bytes, bytes]:
        args = c.body["Cmd"]
        mounts = self._mounts(c)
        self.calls.append(("helper", args[0]))

        def vol_of(path: str) -> tuple[str, str]:
            for target, src in mounts.items():
                if path == target or path.startswith(target + "/"):
                    return src, path[len(target):].lstrip("/")
            raise AssertionError(path)

        if args[0] == "prep":
            res: dict[str, Any] = {"ok": True}
        elif args[0] == "put":
            vol, rel = vol_of(args[1])
            env = dict(e.split("=", 1) for e in c.body.get("Env", []))
            self.files.setdefault(vol, {})[rel] = base64.b64decode(env["SELFMCP_PUT_B64"])
            res = {"ok": True}
        elif args[0] == "usage":
            vol, _ = vol_of(args[1])
            res = {"ok": True, "bytes": sum(len(v) for v in self.files.get(vol, {}).values())}
        elif args[0] == "copy-verify":
            src, _ = vol_of(args[1])
            dst, rel = vol_of(args[2])
            data = self.files.get(src, {})
            for k, v in data.items():
                self.files.setdefault(dst, {})[f"{rel}/{k}"] = v
            res = {"ok": True, "verified": not self.fail_verify, "files": len(data),
                   "bytes": sum(len(v) for v in data.values())}
        else:
            res = {"ok": False, "error": "unknown"}
        return (0 if res["ok"] else 1), (json.dumps(res) + "\n").encode(), b""

    # -------------------------------------------------- networks
    async def networks(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        return [n for n in self.networks_.values() if _match(n.get("Labels", {}), labels)]

    async def network_inspect(self, name: str) -> dict[str, Any] | None:
        return self.networks_.get(name)

    async def network_create(self, body: Mapping[str, Any]) -> str:
        name = str(body["Name"])
        if name in self.networks_:
            raise DockerError(409, "exists")
        self.networks_[name] = {**json.loads(json.dumps(body)), "members": set()}
        self.calls.append(("network_create", name))
        return name

    async def network_remove(self, name: str) -> None:
        n = self.networks_.get(name)
        if n and n["members"]:
            raise DockerError(403, "network has active endpoints")
        self.networks_.pop(name, None)

    async def network_connect(self, net: str, cid: str) -> None:
        c = self._c(cid)
        if c is None or net not in self.networks_:
            raise DockerError(404, "not found")
        if net not in c.networks:
            self._attach(net, c)

    async def network_disconnect(self, net: str, cid: str) -> None:
        c = self._c(cid)
        if c and net in c.networks:
            del c.networks[net]
            self.networks_[net]["members"].discard(c.id)

    # -------------------------------------------------- volumes
    async def volume_inspect(self, name: str) -> dict[str, Any] | None:
        return self.volumes_.get(name)

    async def volume_create(self, name: str, labels: Mapping[str, str],
                            driver_opts: Mapping[str, str] | None = None) -> dict[str, Any]:
        v = {"Name": name, "Labels": dict(labels), "Options": dict(driver_opts or {}),
             "Mountpoint": f"/var/lib/docker/volumes/{name}/_data"}
        self.volumes_.setdefault(name, v)
        return self.volumes_[name]

    async def volume_remove(self, name: str) -> None:
        self.volumes_.pop(name, None)
        self.files.pop(name, None)
        self.calls.append(("volume_remove", name))

    async def volumes(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        return [v for v in self.volumes_.values() if _match(v["Labels"], labels)]


def _default_install(spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    lock = f"lock for {spec.get('identifier') or spec.get('kind')}"
    sha = hashlib.sha256(lock.encode()).hexdigest()
    return 0, {"ok": True, "pin": f"{spec['kind']}:fake+lock:{sha}", "lock_name": "lock",
               "lock_sha256": sha, "lock_text": lock}


def fake_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"token": "t" * 32, "trash_volume": "selfmcp_data", "tick_s": 3600,
                            "install_hosts": ("registry.npmjs.org", "pypi.org",
                                              "files.pythonhosted.org", "git.example.com"),
                            "oci_registries": ("registry.test:5000",)}
    base.update(kw)
    return Settings(**base)


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


async def fake_orchestrator(settings: Settings | None = None, docker: FakeDocker | None = None,
                            clock: Callable[[], float] | None = None) -> Orchestrator:
    """The real engine over ``FakeDocker``; already started, no background ticker."""
    o = Orchestrator(settings or fake_settings(), docker or FakeDocker(),  # type: ignore[arg-type]
                     clock=clock or FakeClock(), scrubber=ValueScrubber())
    await o.startup(ticker=False)
    return o


class FakeOrchestrator:
    """``client.OrchestratorAPI`` backed by the real engine over ``FakeDocker`` (for WS-C3).

    Errors surface as ``client.OrchestratorError`` with the same status/code as over HTTP.
    """

    def __init__(self, engine: Orchestrator) -> None:
        self.engine = engine

    @classmethod
    async def create(cls, **settings: Any) -> FakeOrchestrator:
        return cls(await fake_orchestrator(fake_settings(**settings)))

    @property
    def docker(self) -> FakeDocker:
        return self.engine.docker  # type: ignore[return-value]

    async def _wrap(self, coro: Any) -> Any:
        from selfmcp_orchestrator.client import OrchestratorError

        try:
            return await coro
        except OrchError as e:
            raise OrchestratorError(e.status, e.code, e.message) from None

    async def install(self, spec: InstallSpec) -> InstallResult:
        return await self._wrap(self.engine.install(spec))  # type: ignore[no-any-return]

    async def install_status(self, install_id: str, wait_s: float = 0) -> InstallResult:
        return await self._wrap(  # type: ignore[no-any-return]
            self.engine.wait_install(install_id, max(wait_s, 5.0)))

    async def drop_artifact(self, key: str) -> None:
        await self._wrap(self.engine.drop_artifact(key))

    async def start(self, spec: RunSpec) -> RunnerStatus:
        return await self._wrap(self.engine.start(spec))  # type: ignore[no-any-return]

    async def ensure(self, spec: RunSpec) -> RunnerStatus:
        return await self._wrap(self.engine.ensure(spec))  # type: ignore[no-any-return]

    async def restart(self, spec: RunSpec) -> RunnerStatus:
        return await self._wrap(self.engine.restart(spec))  # type: ignore[no-any-return]

    async def touch(self, instance: str) -> RunnerStatus:
        return await self._wrap(self.engine.touch(instance))  # type: ignore[no-any-return]

    async def stop(self, instance: str) -> RunnerStatus:
        return await self._wrap(self.engine.stop(instance))  # type: ignore[no-any-return]

    async def remove(self, instance: str) -> RemoveResult:
        return await self._wrap(self.engine.remove(instance))  # type: ignore[no-any-return]

    async def status(self, instance: str) -> RunnerStatus:
        async def go() -> RunnerStatus:
            return self.engine.status(instance)
        return await self._wrap(go())  # type: ignore[no-any-return]

    async def runners(self) -> list[RunnerStatus]:
        return self.engine.list_runners()

    async def logs(self, instance: str, tail: int = 200) -> str:
        text: str = await self._wrap(self.engine.logs(instance, tail))
        return text

    async def register_scrub(self, instance: str, values: list[str],
                             ttl_s: float | None = None) -> None:
        self.engine.register_scrub(instance, values, ttl_s)

    async def sandbox(self, spec: SandboxSpec) -> SandboxResult:
        return await self._wrap(self.engine.sandbox(spec))  # type: ignore[no-any-return]

    async def volume_usage(self, instance: str, name: str) -> int:
        return await self._wrap(self.engine.volume_usage(instance, name))  # type: ignore[no-any-return]

    async def clear_volume(self, instance: str, name: str) -> dict[str, Any]:
        return await self._wrap(self.engine.clear_volume(instance, name))  # type: ignore[no-any-return]


if __debug__:  # static check that the fake satisfies the client protocol
    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from selfmcp_orchestrator.client import OrchestratorAPI

        _check: OrchestratorAPI = FakeOrchestrator(None)  # type: ignore[arg-type]
