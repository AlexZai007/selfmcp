"""The orchestrator engine: installs, runners, networks, egress proxy, volumes (ARCH §4.7, §4.8).

Concurrency rules:
- one ``asyncio.Lock`` per instance; ``start`` refuses while it is held or while a container
  of the instance runs (service instances never overlap, ADR 0020 #8); ``ensure`` waits;
- stop = Docker stop (SIGTERM, kill after ``stop_timeout_s``) -> wait for exit -> remove;
- one install at a time, at most ``install_queue_max`` queued (ADR 0020 #36).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from selfmcp_orchestrator import bodies as B
from selfmcp_orchestrator.config import Settings
from selfmcp_orchestrator.docker import Docker, DockerError, tar_of
from selfmcp_orchestrator.egress import (
    FirewallFiles,
    ProxyRule,
    allocate,
    host_allowed,
    policy_json,
)
from selfmcp_orchestrator.models import (
    IMAGE_ID_RE,
    InstallResult,
    InstallSpec,
    RemoveResult,
    RunnerStatus,
    RunSpec,
    SandboxResult,
    SandboxSpec,
)
from selfmcp_orchestrator.scrub import LogScrubber, ValueScrubber

log = logging.getLogger("selfmcp.orchestrator")
RESULT_PREFIX = "SELFMCP_INSTALL_RESULT "
LOG_KEEP = 4096
LAUNCHER_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")


class OrchError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BadRequest(OrchError):
    pass


class NotFound(OrchError):
    status, code = 404, "not_found"


class Conflict(OrchError):
    status, code = 409, "conflict"


class BudgetExceeded(OrchError):
    status, code = 409, "budget_exceeded"


class TooBusy(OrchError):
    status, code = 429, "install_queue_full"


class EngineTooOld(OrchError):
    status, code = 503, "engine_too_old"


@dataclass
class Runner:
    spec: RunSpec
    state: str = "stopped"
    cid: str | None = None
    network: str | None = None
    subnet: str | None = None
    app_token: str | None = None
    started_at: float | None = None
    last_used: float | None = None
    restarts: int = 0
    backoff_until: float | None = None
    last_exit: int | None = None
    error: str | None = None
    last_log: str = ""
    adopted: bool = False
    scrub_pending: bool = False  # adopted: logs withheld until the app re-registers values
    over_quota: tuple[str, ...] = ()

    def status(self) -> RunnerStatus:
        return RunnerStatus(
            instance=self.spec.instance, connector=self.spec.connector, mode=self.spec.mode,
            state=self.state, container=self.cid,  # type: ignore[arg-type]
            socket=f"{self.spec.instance}/bridge.sock" if self.state == "running" else None,
            app_token=self.app_token if self.state == "running" else None,
            started_at=self.started_at, last_used=self.last_used, restarts=self.restarts,
            last_exit=self.last_exit, error=self.error, memory_mb=self.spec.limits.memory_mb,
            over_quota=self.over_quota)


@dataclass
class _Install:
    spec: InstallSpec
    result: InstallResult
    task: asyncio.Task[None] | None = None


@dataclass
class Orchestrator:
    s: Settings
    docker: Docker
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    clock_real: Callable[[], float] = time.monotonic  # real waits (never a test FakeClock)
    scrubber: LogScrubber = field(default_factory=ValueScrubber)
    firewall: FirewallFiles | None = None

    def __post_init__(self) -> None:
        self.runners: dict[str, Runner] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.installs: dict[str, _Install] = {}
        self.install_sem = asyncio.Semaphore(1)
        self.sandbox_sem = asyncio.Semaphore(1)
        self.net_lock = asyncio.Lock()
        self.policy_lock = asyncio.Lock()
        self.proxy_rules: dict[str, ProxyRule] = {}
        self.subpath = True
        self._last_quota = 0.0
        self._ticker: asyncio.Task[None] | None = None
        self._quota_task: asyncio.Task[None] | None = None
        if self.firewall is None:
            self.firewall = FirewallFiles(self.s.firewall_state_dir, self.s.firewall == "host")

    # ================================================================== lifecycle
    async def startup(self, *, ticker: bool = True) -> None:
        await self.docker.negotiate()
        mode = self.s.socket_mode
        if mode == "auto":
            if self.docker.supports_subpath:
                mode = "subpath"
            elif self.s.allow_legacy_engine:
                mode = "instance-volume"
            else:
                raise EngineTooOld(
                    f"Docker Engine {self.docker.engine_version} (API "
                    f"{self.docker.api[0]}.{self.docker.api[1]}) has no volume subpath; "
                    "Engine >= 26 is required (ARCH R33)")
        if mode == "subpath" and not self.docker.supports_subpath:
            raise EngineTooOld("socket_mode=subpath needs Docker API >= 1.45")
        self.subpath = mode == "subpath"
        for vol in (self.s.sockets_volume, self.s.policy_volume):
            if await self.docker.volume_inspect(vol) is None:
                await self.docker.volume_create(vol, B.labels(self.s, "infra"))
        await self.adopt()
        if ticker:
            self._ticker = asyncio.create_task(self._tick_loop())

    async def shutdown(self) -> None:
        for t in (self._ticker, self._quota_task):
            if t and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        await self.docker.aclose()

    async def adopt(self) -> None:
        """Rebuild the runner table from labelled containers after an orchestrator restart.
        The scrubber is rebuilt from the container's own env (secret env names are in a
        label, values in the env; both bridge tokens); TTL setup answers are only in the
        app, so logs stay withheld (409) until it calls ``/scrub`` again. A crashed adopted
        service goes to ``needs_start`` and the app starts it again with its secrets."""
        for c in await self.docker.containers({B.ROLE: "runner", B.PREFIX: self.s.prefix}):
            lab = c.get("Labels") or {}
            try:
                spec = RunSpec.model_validate_json(lab.get(B.SPEC, ""))
            except ValueError:
                continue
            info = await self.docker.inspect(c["Id"])
            if info is None:
                continue
            env = dict(e.split("=", 1) for e in info["Config"].get("Env") or [] if "=" in e)
            keys = [k for k in lab.get(B.SECRET_KEYS, "").split(",") if k]
            self.scrubber.register(spec.instance, [
                env[k] for k in (*keys, "SELFMCP_BRIDGE_APP_TOKEN", "SELFMCP_BRIDGE_TOKEN")
                if env.get(k)])
            r = Runner(spec=spec, cid=c["Id"], adopted=True,
                       network=info["HostConfig"].get("NetworkMode"),
                       app_token=env.get("SELFMCP_BRIDGE_APP_TOKEN"),
                       started_at=self.clock(), last_used=self.clock())
            r.state = "running" if info["State"].get("Running") else "needs_start"
            r.scrub_pending = True
            self.runners[spec.instance] = r
            if r.network and spec.network.egress == "allow":
                net = await self.docker.network_inspect(r.network)
                cfg = ((net or {}).get("IPAM") or {}).get("Config") or []
                if cfg:
                    r.subnet = cfg[0].get("Subnet")
                    self.proxy_rules[spec.instance] = ProxyRule(
                        r.subnet or "", spec.instance, spec.network.hosts)
        if self.proxy_rules:
            await self._write_policy()

    def _lock(self, instance: str) -> asyncio.Lock:
        return self.locks.setdefault(instance, asyncio.Lock())

    # ================================================================== runners: API
    async def start(self, spec: RunSpec) -> RunnerStatus:
        """Start an instance; refused while its lock is held or it is already running."""
        lock = self._lock(spec.instance)
        if lock.locked():
            raise Conflict(f"instance {spec.instance} is busy (start/stop in progress); "
                           "a second start is refused")
        async with lock:
            cur = self.runners.get(spec.instance)
            if cur and cur.state in ("running", "starting", "stopping"):
                raise Conflict(f"instance {spec.instance} is already running")
            return await self._start_locked(spec, cur)

    async def ensure(self, spec: RunSpec) -> RunnerStatus:
        """On-demand path: wait for the lock, start if not running, mark used."""
        async with self._lock(spec.instance):
            cur = self.runners.get(spec.instance)
            if cur and cur.state == "running":
                if cur.spec != spec and not cur.adopted:
                    raise Conflict("instance runs with a different spec; restart it")
                cur.last_used = self.clock()
                return cur.status()
            return await self._start_locked(spec, cur)

    async def touch(self, instance: str) -> RunnerStatus:
        r = self._get(instance)
        r.last_used = self.clock()
        return r.status()

    async def stop(self, instance: str) -> RunnerStatus:
        r = self._get(instance)
        async with self._lock(instance):
            await self._stop_locked(r, "stopped")
            r.restarts, r.backoff_until, r.error = 0, None, None
            return r.status()

    async def restart(self, spec: RunSpec) -> RunnerStatus:
        lock = self._lock(spec.instance)
        if lock.locked():
            raise Conflict(f"instance {spec.instance} is busy")
        async with lock:
            cur = self.runners.get(spec.instance)
            if cur and cur.state not in ("stopped", "error", "needs_start"):
                await self._stop_locked(cur, "stopped")
            return await self._start_locked(spec, cur)

    def status(self, instance: str) -> RunnerStatus:
        return self._get(instance).status()

    def list_runners(self) -> list[RunnerStatus]:
        return [r.status() for r in sorted(self.runners.values(), key=lambda r: r.spec.instance)]

    async def logs(self, instance: str, tail: int = 200) -> str:
        r = self._get(instance)
        if r.scrub_pending:
            raise Conflict("logs are withheld after an orchestrator restart until the app "
                           "registers its scrub values again (POST /runners/{id}/scrub)")
        if r.cid and r.state in ("running", "stopping"):
            out, err = await self.docker.logs(r.cid, tail=min(max(tail, 1), 5000))
            text = (out + err).decode(errors="replace")
        else:
            text = r.last_log
        return self.scrubber.scrub(instance, text)

    async def stats(self, instance: str) -> dict[str, Any]:
        r = self._get(instance)
        if not r.cid or r.state != "running":
            raise Conflict("instance is not running")
        st = await self.docker.stats(r.cid)
        mem = st.get("memory_stats") or {}
        usage = int(mem.get("usage", 0))
        cache = int((mem.get("stats") or {}).get("inactive_file", 0))
        return {"memory_bytes": usage - cache, "limit_bytes": int(mem.get("limit", 0)),
                "pids": int((st.get("pids_stats") or {}).get("current", 0))}

    def register_scrub(self, instance: str, values: list[str], ttl_s: float | None) -> None:
        self.scrubber.register(instance, values, ttl_s)
        r = self.runners.get(instance)
        if r is not None:
            r.scrub_pending = False

    def _get(self, instance: str) -> Runner:
        r = self.runners.get(instance)
        if r is None:
            raise NotFound(f"no runner for instance {instance}")
        return r

    # ================================================================== runners: internals
    def _check_budget(self, spec: RunSpec) -> None:
        if spec.limits.memory_mb > self.s.memory_cap_mb:
            raise BadRequest(f"memory {spec.limits.memory_mb} MB is over the host cap "
                             f"{self.s.memory_cap_mb} MB")
        if spec.mode != "service":
            return
        used = sum(r.spec.limits.memory_mb for r in self.runners.values()
                   if r.spec.mode == "service" and r.spec.instance != spec.instance
                   and r.state in ("running", "starting", "backoff", "stopping"))
        if used + spec.limits.memory_mb > self.s.service_budget_mb:
            raise BudgetExceeded(
                f"service budget is {self.s.service_budget_mb} MB: {used} MB in use, "
                f"{spec.limits.memory_mb} MB requested")

    async def _make_room(self, spec: RunSpec) -> None:
        if spec.mode != "on_demand":
            return
        running = [r for r in self.runners.values() if r.spec.mode == "on_demand"
                   and r.state == "running" and r.spec.instance != spec.instance]
        while len(running) >= self.s.on_demand_max:
            idle = sorted((r for r in running if not self._lock(r.spec.instance).locked()),
                          key=lambda r: r.last_used or 0.0)
            if not idle:
                raise Conflict(f"on-demand cap ({self.s.on_demand_max}) reached")
            victim = idle[0]
            async with self._lock(victim.spec.instance):
                await self._stop_locked(victim, "stopped")
            running.remove(victim)

    async def _start_locked(self, spec: RunSpec, cur: Runner | None) -> RunnerStatus:
        if spec.network.cidrs and self.s.firewall != "host":
            raise BadRequest("CIDR egress needs firewall=host (the DOCKER-USER rules); "
                             "without it allow runners reach host names via the proxy only")
        image = B.runtime_image(self.s, spec.runtime)
        if spec.runtime == "oci":
            image = await self._oci_runnable(spec.image or "", spec.approved_registries)
        self._check_budget(spec)
        await self._make_room(spec)
        r = cur or Runner(spec=spec)
        r.spec, r.adopted, r.state, r.error = spec, False, "starting", None
        r.scrub_pending = False
        self.runners[spec.instance] = r
        try:
            if spec.artifact and await self.docker.volume_inspect(
                    B.artifact_volume(self.s, spec.artifact)) is None:
                raise Conflict(f"artifact {spec.artifact} is not installed")
            await self._prep_bridge_dir(spec.instance)
            for v in spec.volumes:
                await self._ensure_conn_volume(spec.instance, v.name, v.size_mb)
            proxy_ip = await self._net_up(r)
            app_token, conn_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.scrubber.register(spec.instance, [*spec.secret_env.values(), app_token,
                                                   conn_token])
            name = self.s.name("run", spec.instance)
            stale = await self.docker.inspect(name)
            if stale is not None:
                if stale["State"].get("Running"):
                    raise Conflict(f"a container for {spec.instance} is still running")
                await self.docker.remove(name)
            body = B.run_body(self.s, spec, image=image,
                              network=r.network or "none", subpath=self.subpath,
                              app_token=app_token, connector_token=conn_token,
                              proxy_ip=proxy_ip)
            r.cid = await self.docker.create(name, body)
            await self.docker.start(r.cid)
        except OrchError as e:
            await self._cleanup(r)
            r.state, r.error = ("error", e.message) if not isinstance(
                e, Conflict | BudgetExceeded) else ("stopped", e.message)
            raise
        except DockerError as e:
            await self._cleanup(r)
            r.state, r.error = "error", self.scrubber.scrub(spec.instance, e.message)
            raise BadRequest(f"start failed: {r.error}") from None
        r.app_token = app_token
        r.state, r.started_at, r.last_used = "running", self.clock(), self.clock()
        log.info("runner started instance=%s mode=%s egress=%s", spec.instance, spec.mode,
                 spec.network.egress)
        return r.status()

    async def _oci_runnable(self, image: str, approved: tuple[str, ...] = ()) -> str:
        """Runs only OCI images built on a SelfMCP runner base (they carry the bridge):
        pulled from an allowed or owner-approved registry, or built here from an approved
        Dockerfile (image id). Arbitrary images without the bridge stay refused: they need
        an attach bridge, not built in alpha (ADR 0029, ADR 0057)."""
        if not IMAGE_ID_RE.match(image):  # an image id = built here (ADR 0057)
            self._check_oci(image, approved)
        info = await self.docker.image_inspect(image)
        if info is None:
            raise Conflict(f"image {image} is not installed (pull it with an oci install)")
        labels = (info.get("Config") or {}).get("Labels") or {}
        if labels.get(B.RUNNER_BASE_LABEL) not in ("python", "node"):
            raise BadRequest("this image is not built on a SelfMCP runner base (no bridge); "
                             "build it with a Dockerfile FROM a runner base")
        return image

    async def _stop_locked(self, r: Runner, final: str) -> None:
        if r.cid:
            r.state = "stopping"
            with contextlib.suppress(DockerError):
                await self.docker.stop(r.cid, self.s.stop_timeout_s)
                await self.docker.wait(r.cid, self.s.stop_timeout_s + 5)
            await self._capture_exit(r)
        await self._cleanup(r)
        r.state, r.app_token = final, None

    async def _capture_exit(self, r: Runner) -> None:
        if not r.cid:
            return
        with contextlib.suppress(DockerError):
            info = await self.docker.inspect(r.cid)
            if info:
                r.last_exit = int(info["State"].get("ExitCode", -1))
            out, err = await self.docker.logs(r.cid, tail=100)
            text = (out + err).decode(errors="replace")[-LOG_KEEP:]
            r.last_log = self.scrubber.scrub(r.spec.instance, text)

    async def _cleanup(self, r: Runner) -> None:
        if r.cid:
            with contextlib.suppress(DockerError):
                await self.docker.remove(r.cid)
            r.cid = None
        await self._net_down(r)

    # ------------------------------------------------------------------ helpers
    async def _helper(self, args: list[str], mounts: list[dict[str, Any]],
                      env: dict[str, str] | None = None, timeout_s: float = 600) -> dict[str, Any]:
        name = self.s.name("helper", secrets.token_hex(4))
        code, out, err = await self.docker.run_to_end(
            name, B.helper_body(self.s, args, mounts, env), timeout_s)
        line = out.decode(errors="replace").strip().splitlines()[-1:] or ["{}"]
        try:
            res = dict(json.loads(line[0]))
        except ValueError:
            res = {"ok": False, "error": err.decode(errors="replace")[-300:]}
        if code != 0 or not res.get("ok"):
            raise BadRequest(f"volume helper {args[0]} failed: {res.get('error', code)}")
        return res

    async def _prep_bridge_dir(self, instance: str) -> None:
        await self._helper(["prep", "/s", str(B.BRIDGE_UID), "0755", instance],
                           [{"Type": "volume", "Source": self.s.sockets_volume, "Target": "/s"}])
        if self.subpath:
            return
        vol = self.s.name("bridge", instance)
        if await self.docker.volume_inspect(vol) is None:
            shared = await self.docker.volume_inspect(self.s.sockets_volume)
            mp = (shared or {}).get("Mountpoint")
            if not mp:
                raise BadRequest("cannot find the bridge sockets volume mountpoint")
            await self.docker.volume_create(
                vol, B.labels(self.s, "bridge", **{B.INSTANCE: instance}),
                {"type": "none", "o": "bind", "device": f"{mp}/{instance}"})

    async def _ensure_conn_volume(self, instance: str, name: str, size_mb: int) -> None:
        vol = B.conn_volume(self.s, instance, name)
        if await self.docker.volume_inspect(vol) is not None:
            return
        await self.docker.volume_create(vol, B.labels(
            self.s, "volume", **{B.INSTANCE: instance, "selfmcp.volume": name,
                                 "selfmcp.size_mb": str(size_mb)}))
        await self._helper(["prep", "/v", str(B.CONNECTOR_UID), "0700"],
                           [{"Type": "volume", "Source": vol, "Target": "/v"}])

    # ------------------------------------------------------------------ networks
    async def _used_subnets(self) -> list[str]:
        used = []
        for n in await self.docker.networks({}):
            for c in ((n.get("IPAM") or {}).get("Config") or []):
                if c.get("Subnet"):
                    used.append(c["Subnet"])
        return used

    async def _create_network(self, name: str, egress: str, owner: str) -> str | None:
        """Create the per-runner network; returns its subnet (None for ``none``)."""
        async with self.net_lock:
            if await self.docker.network_inspect(name) is not None:
                await self.docker.network_remove(name)
            body: dict[str, Any] = {
                "Name": name, "Driver": "bridge", "CheckDuplicate": True, "EnableIPv6": False,
                "Labels": B.labels(self.s, "network", **{B.INSTANCE: owner,
                                                         "selfmcp.egress": egress}),
                "Options": {"com.docker.network.bridge.enable_icc":
                            "true" if egress == "allow" else "false"},
            }
            subnet = None
            # `allow` (and install) networks are internal unless the host firewall applies
            # the DOCKER-USER rules: the egress proxy is a member and reaches the internet over
            # its own network, so the runner has no other way out (fail closed, ADR 0029).
            if egress == "none" or (egress == "allow" and self.s.firewall != "host"):
                body["Internal"] = True
            if egress != "none":
                pool = self.s.allow_pool if egress == "allow" else self.s.public_pool
                subnet = allocate(pool, self.s.subnet_prefix, await self._used_subnets())
                body["IPAM"] = {"Driver": "default", "Config": [{"Subnet": subnet}]}
            await self.docker.network_create(body)
            return subnet

    async def _net_up(self, r: Runner) -> str | None:
        spec = r.spec
        r.network = self.s.name("rn", spec.instance)
        r.subnet = await self._create_network(r.network, spec.network.egress, spec.instance)
        if spec.network.egress != "allow":
            return None
        assert r.subnet
        proxy_ip = await self._attach_proxy(r.network)
        self.proxy_rules[spec.instance] = ProxyRule(r.subnet, spec.instance, spec.network.hosts)
        await self._write_policy()
        assert self.firewall
        serial = self.firewall.write(spec.instance, r.subnet, spec.network.cidrs)
        await self._firewall_applied(spec.instance, serial)
        return proxy_ip

    async def _firewall_applied(self, name: str, serial: str | None) -> None:
        """Wait until the host unit applied ``name``'s rule file (its ack carries the serial);
        a runner never starts before its DOCKER-USER rules exist (firewall=host only)."""
        if serial is None or self.s.firewall_ack_timeout_s <= 0:
            return
        assert self.firewall
        deadline = self.clock_real() + self.s.firewall_ack_timeout_s
        while not self.firewall.applied(name, serial):
            if self.clock_real() >= deadline:
                raise BadRequest(f"host firewall did not apply the rules for {name} within "
                                 f"{self.s.firewall_ack_timeout_s:.0f} s (is the "
                                 "selfmcp-docker-user path unit running?)")
            await asyncio.sleep(0.1)

    async def _net_down(self, r: Runner) -> None:
        if r.network:
            if self.proxy_rules.pop(r.spec.instance, None) is not None:
                with contextlib.suppress(DockerError, OrchError):
                    await self._write_policy()
                with contextlib.suppress(DockerError):
                    await self.docker.network_disconnect(r.network, self.s.name("egress-proxy"))
            assert self.firewall
            self.firewall.remove(r.spec.instance)
            with contextlib.suppress(DockerError):
                await self.docker.network_remove(r.network)
        r.network, r.subnet = None, None

    async def _ensure_proxy(self) -> str:
        name = self.s.name("egress-proxy")
        info = await self.docker.inspect(name)
        if info is not None and info["State"].get("Running"):
            return name
        if info is not None:
            await self.docker.remove(name)
        net = self.s.name("egress")
        if await self.docker.network_inspect(net) is None:
            async with self.net_lock:
                subnet = allocate(self.s.public_pool, self.s.subnet_prefix,
                                  await self._used_subnets())
                await self.docker.network_create({
                    "Name": net, "Driver": "bridge", "CheckDuplicate": True,
                    "Labels": B.labels(self.s, "network", **{"selfmcp.egress": "proxy"}),
                    "IPAM": {"Driver": "default", "Config": [{"Subnet": subnet}]},
                    "Options": {"com.docker.network.bridge.enable_icc": "false"}})
        if not self.proxy_rules:
            await self._write_policy()
        cid = await self.docker.create(name, B.proxy_body(self.s, net))
        for extra in self.s.egress_extra_networks:
            await self.docker.network_connect(extra, cid)
        await self.docker.start(cid)
        return name

    async def _attach_proxy(self, network: str) -> str:
        name = await self._ensure_proxy()
        await self.docker.network_connect(network, name)
        info = await self.docker.inspect(name)
        ip = (((info or {}).get("NetworkSettings") or {}).get("Networks") or {}).get(
            network, {}).get("IPAddress")
        if not ip:
            raise BadRequest("egress proxy has no address on the runner network")
        return str(ip)

    async def _write_policy(self) -> None:
        async with self.policy_lock:
            text = policy_json(self.proxy_rules.values(), self.s.egress_allow_private)
            await self._helper(
                ["put", "/p/policy.json"],
                [{"Type": "volume", "Source": self.s.policy_volume, "Target": "/p"}],
                {"SELFMCP_PUT_B64": base64.b64encode(text.encode()).decode()})

    # ================================================================== supervision
    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.tick_s)
            try:
                await self.tick()
            except Exception:  # keep supervising whatever one tick hits
                log.exception("supervisor tick failed")

    async def tick(self) -> None:
        """One supervision pass. Every decision taken before the lock is re-checked under
        it: a ``restart``/``ensure`` that landed in between wins (new cid, fresh use)."""
        now = self.clock()
        for r in list(self.runners.values()):
            inst = r.spec.instance
            lock = self._lock(inst)
            if lock.locked():
                continue
            if r.state == "running" and r.cid:
                cid = r.cid
                info = await self.docker.inspect(cid)
                alive = bool(info and info["State"].get("Running"))
                if not alive:
                    async with lock:
                        if r.cid != cid or r.state != "running":
                            continue
                        await self._capture_exit(r)
                        await self._cleanup(r)
                        await self._crashed(r, now)
                    continue
                if r.spec.mode == "service" and r.started_at and \
                        now - r.started_at > self.s.stable_after_s:
                    r.restarts = 0
                if self._idle(r, now):
                    async with lock:
                        if r.cid != cid or r.state != "running" or not self._idle(r, now):
                            continue
                        await self._stop_locked(r, "stopped")
                    log.info("idle stop instance=%s", inst)
            elif r.state == "backoff" and r.backoff_until is not None and now >= r.backoff_until:
                async with lock:
                    if r.state != "backoff" or r.backoff_until is None or \
                            now < r.backoff_until:
                        continue
                    try:
                        await self._start_locked(r.spec, r)
                    except OrchError as e:
                        await self._crashed(r, self.clock(), e.message)
        if now - self._last_quota >= self.s.quota_every_s and (
                self._quota_task is None or self._quota_task.done()):
            # never inline: a slow or huge volume must not stall crash/idle supervision
            self._last_quota = now
            self._quota_task = asyncio.create_task(self._quota_safe())

    def _idle(self, r: Runner, now: float) -> bool:
        return (r.spec.mode == "on_demand" and r.last_used is not None
                and now - r.last_used > r.spec.idle_stop_min * 60)

    async def _quota_safe(self) -> None:
        try:
            await self.check_quotas()
        except Exception:
            log.exception("quota sample failed")

    async def _crashed(self, r: Runner, now: float, why: str | None = None) -> None:
        if r.spec.mode != "service":
            r.state = "stopped"
            return
        if r.adopted:
            r.state, r.error = "needs_start", "service exited; the app must start it again"
            return
        r.restarts += 1
        if r.restarts > len(self.s.backoff_s):
            r.state = "error"
            r.error = why or f"crash loop: exited {r.restarts} times (last code {r.last_exit})"
            r.backoff_until = None
            log.warning("instance %s in error after %s restarts", r.spec.instance, r.restarts)
            return
        r.state = "backoff"
        r.backoff_until = now + self.s.backoff_s[r.restarts - 1]
        r.error = why

    async def check_quotas(self) -> None:
        for r in list(self.runners.values()):
            over = []
            for v in r.spec.volumes:
                with contextlib.suppress(OrchError, DockerError):
                    used = await self.volume_usage(r.spec.instance, v.name)
                    if used > v.size_mb * 1024 * 1024:
                        over.append(v.name)
            r.over_quota = tuple(over)

    async def volume_usage(self, instance: str, name: str) -> int:
        vol = B.conn_volume(self.s, instance, name)
        if await self.docker.volume_inspect(vol) is None:
            raise NotFound(f"volume {name} of {instance} does not exist")
        res = await self._helper(["usage", "/v"], [{"Type": "volume", "Source": vol,
                                                    "Target": "/v", "ReadOnly": True}],
                                 timeout_s=self.s.quota_volume_timeout_s)
        return int(res.get("bytes", 0))

    async def clear_volume(self, instance: str, name: str) -> dict[str, object]:
        """The owner's "Clear" of an MCP's data folder (ADR 0100): stop the runner, copy the
        volume into the server trash, verify, then remove it; the next start creates an
        empty one. A failed verify keeps the volume (never delete user data)."""
        async with self._lock(instance):
            r = self.runners.get(instance)
            if r and r.state not in ("stopped", "error", "needs_start"):
                await self._stop_locked(r, "stopped")
            vol = B.conn_volume(self.s, instance, name)
            if await self.docker.volume_inspect(vol) is None:
                return {"volume": vol, "trash": None, "verified": True, "removed": False,
                        "bytes": 0}
            if not self.s.trash_volume:
                raise Conflict("no trash volume configured; refusing to remove data")
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.wall()))
            dest = f"/t/{self.s.trash_dir}/{ts}/{vol}"
            res = await self._helper(
                ["copy-verify", "/src", dest],
                [{"Type": "volume", "Source": vol, "Target": "/src", "ReadOnly": True},
                 {"Type": "volume", "Source": self.s.trash_volume, "Target": "/t"}])
            verified = bool(res.get("verified"))
            if verified:
                await self.docker.volume_remove(vol)
            return {"volume": vol, "trash": dest[len("/t/"):], "verified": verified,
                    "removed": verified, "bytes": res.get("bytes")}

    # ================================================================== remove
    async def remove(self, instance: str) -> RemoveResult:
        """Stop, copy every volume of the instance into the server trash, verify, and only
        then remove the volume (ADR 0020 #35). A failed verify keeps the volume."""
        async with self._lock(instance):
            r = self.runners.get(instance)
            if r and r.state not in ("stopped", "error", "needs_start"):
                await self._stop_locked(r, "stopped")
            vols = await self.docker.volumes({B.ROLE: "volume", B.PREFIX: self.s.prefix,
                                              B.INSTANCE: instance})
            if vols and not self.s.trash_volume:
                raise Conflict("no trash volume configured; refusing to remove data")
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.wall()))
            out: list[dict[str, object]] = []
            for v in sorted(vols, key=lambda v: str(v["Name"])):
                name = str(v["Name"])
                dest = f"/t/{self.s.trash_dir}/{ts}/{name}"
                res = await self._helper(
                    ["copy-verify", "/src", dest],
                    [{"Type": "volume", "Source": name, "Target": "/src", "ReadOnly": True},
                     {"Type": "volume", "Source": self.s.trash_volume, "Target": "/t"}])
                verified = bool(res.get("verified"))
                if verified:
                    await self.docker.volume_remove(name)
                out.append({"volume": name, "trash": dest[len("/t/"):], "verified": verified,
                            "removed": verified, "files": res.get("files"),
                            "bytes": res.get("bytes")})
            if not self.subpath:
                with contextlib.suppress(DockerError):
                    await self.docker.volume_remove(self.s.name("bridge", instance))
            self.runners.pop(instance, None)
            self.scrubber.forget(instance)
            return RemoveResult(instance=instance, volumes=out)

    # ================================================================== installs
    def _install_hosts(self, spec: InstallSpec) -> tuple[str, ...]:
        hosts = list(spec.hosts)
        if not hosts:
            if spec.kind == "npm" or spec.build == "node":
                hosts.append("registry.npmjs.org")
            if spec.kind == "pypi" or spec.build == "python":
                hosts += ["pypi.org", "files.pythonhosted.org"]
            if spec.kind == "git" and spec.url:
                h = urlsplit(spec.url).hostname
                if h:
                    hosts.append(h)
        for h in hosts:
            if not host_allowed(self.s.install_hosts, h):
                raise BadRequest(f"install host {h} is not on the install allow-list")
        return tuple(hosts)

    async def install(self, spec: InstallSpec) -> InstallResult:
        if spec.kind == "oci":
            self._check_oci(spec.image or "", spec.approved_registries)
        else:
            self._install_hosts(spec)
            for h in spec.build_hosts:
                if not (host_allowed(self.s.install_hosts, h)
                        or h in self.s.oci_registries or h in spec.approved_registries):
                    raise BadRequest(f"build host {h} is neither an install host nor an "
                                     "approved registry")
        pending = sum(1 for i in self.installs.values()
                      if i.result.state in ("queued", "running"))
        if pending >= self.s.install_queue_max:
            raise TooBusy(f"install queue is full ({self.s.install_queue_max})")
        iid = "i_" + secrets.token_hex(8)
        rec = _Install(spec, InstallResult(id=iid, state="queued", connector=spec.connector,
                                           kind=spec.kind))
        self.installs[iid] = rec
        rec.task = asyncio.create_task(self._run_install(rec))
        return rec.result

    def install_status(self, iid: str) -> InstallResult:
        rec = self.installs.get(iid)
        if rec is None:
            raise NotFound(f"no install {iid}")
        return rec.result

    async def wait_install(self, iid: str, timeout_s: float) -> InstallResult:
        rec = self.installs.get(iid)
        if rec is None:
            raise NotFound(f"no install {iid}")
        if rec.task:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(rec.task), timeout_s)
        return rec.result

    def _check_oci(self, image: str, approved: tuple[str, ...] = ()) -> None:
        """The operator's allow-list (``SELFMCP_ORCH_OCI_REGISTRIES``: the GHCR mirror, test
        registries) plus third-party hosts the owner approved (``registry.allow``, sent by
        core per install, ADR 0057)."""
        first = image.split("/", 1)[0].lower()
        if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
            raise BadRequest("oci images need an explicit registry host")
        if first not in self.s.oci_registries and first not in approved:
            raise BadRequest(f"registry {first} is not on the allow-list; a third-party "
                             "registry needs the owner's approval (registry.allow)")

    async def _run_install(self, rec: _Install) -> None:
        res = rec.result
        async with self.install_sem:
            res.state = "running"
            try:
                if rec.spec.kind == "oci":
                    await self._install_oci(rec.spec, res)
                else:
                    await self._install_artifact(rec.spec, res)
                    if rec.spec.build == "dockerfile" and rec.spec.build_approval:
                        await self._build(rec.spec, res)
                res.state = "done"
            except (OrchError, DockerError) as e:
                res.state = "error"
                res.error = getattr(e, "message", str(e))[:500]
            except Exception as e:  # report, never kill the orchestrator
                log.exception("install %s failed", res.id)
                res.state, res.error = "error", f"internal: {type(e).__name__}"

    async def _install_oci(self, spec: InstallSpec, res: InstallResult) -> None:
        image = spec.image or ""
        await self.docker.image_pull(image)
        info = await self.docker.image_inspect(image)
        repo = image.split("@", 1)[0]
        head, _, last = repo.rpartition("/")
        repo = f"{head}/{last.split(':', 1)[0]}"
        digests = [d for d in (info or {}).get("RepoDigests") or [] if d.startswith(repo + "@")]
        if not digests:
            raise BadRequest("pulled image has no repo digest")
        if "@" in image and image not in digests:
            raise BadRequest("pulled digest differs from the pin")
        res.image = digests[0]
        res.pin = f"oci:{digests[0]}"

    async def _install_artifact(self, spec: InstallSpec, res: InstallResult) -> None:
        key = secrets.token_hex(12)
        vol = B.artifact_volume(self.s, key)
        await self.docker.volume_create(vol, B.labels(self.s, "artifact", **{
            B.CONNECTOR: spec.connector, "selfmcp.artifact": key}))
        await self._helper(["prep", "/v", str(B.CONNECTOR_UID), "0755"],
                           [{"Type": "volume", "Source": vol, "Target": "/v"}])
        net = self.s.name("in", res.id.removeprefix("i_"))
        holder = Runner(spec=RunSpec(instance="install", connector=spec.connector,
                                     runtime="python", artifact=key, command=("true",)))
        ok = False
        try:
            subnet = await self._create_network(net, "allow", res.id)
            assert subnet
            proxy_ip = await self._attach_proxy(net)
            self.proxy_rules[res.id] = ProxyRule(subnet, res.id, self._install_hosts(spec))
            await self._write_policy()
            assert self.firewall  # own subnet (the proxy) only, no CIDRs
            await self._firewall_applied(res.id, self.firewall.write(res.id, subnet, ()))
            holder.network = net
            runtime = "node" if (spec.kind == "npm" or spec.build == "node") else "python"
            body = B.install_body(self.s, image=B.runtime_image(self.s, runtime), artifact=key,
                                  network=net, proxy_ip=proxy_ip, install_id=res.id,
                                  connector=spec.connector)
            files: dict[str, bytes] = {"src/spec.json": spec.model_dump_json(
                exclude={"source_b64"}).encode()}
            if spec.source_b64:
                files["src/source.tar.gz"] = base64.b64decode(spec.source_b64)
            code, out, err = await self.docker.run_to_end(
                self.s.name("install", res.id.removeprefix("i_")), body,
                self.s.install_timeout_s, archive=("/", tar_of(files, uid=B.CONNECTOR_UID)))
            res.log = self.scrubber.scrub(spec.connector, err.decode(errors="replace"))[-LOG_KEEP:]
            result: dict[str, Any] = {}
            for line in out.decode(errors="replace").splitlines():
                if line.startswith(RESULT_PREFIX):
                    with contextlib.suppress(ValueError):
                        result = json.loads(line[len(RESULT_PREFIX):])
            if code == 124:
                raise BadRequest(f"install timed out after {self.s.install_timeout_s:.0f} s")
            if code != 0 or not result.get("ok"):
                raise BadRequest(f"install failed: {result.get('error', f'exit {code}')}")
            res.artifact, res.pin = key, str(result["pin"])
            res.lock_name, res.lock_sha256 = result.get("lock_name"), result.get("lock_sha256")
            res.lock_text = result.get("lock_text")
            launcher = result.get("launcher")
            if isinstance(launcher, str) and LAUNCHER_RE.match(launcher):
                res.launcher = launcher
            ok = True
        finally:
            self.proxy_rules.pop(res.id, None)
            assert self.firewall
            self.firewall.remove(res.id)
            with contextlib.suppress(DockerError, OrchError):
                await self._write_policy()
            with contextlib.suppress(DockerError):
                await self.docker.network_disconnect(net, self.s.name("egress-proxy"))
                await self.docker.network_remove(net)
            if not ok:  # a failed build output is not user data
                with contextlib.suppress(DockerError):
                    await self.docker.volume_remove(vol)

    async def _build(self, spec: InstallSpec, res: InstallResult) -> None:
        """Approved Dockerfile build over the fetched source (ADR 0057). The Dockerfile the
        install read must be the one the owner approved; the source volume is dropped after."""
        from selfmcp_orchestrator.build import BuildRefused, build_image

        key = res.artifact
        assert key
        try:
            if res.lock_sha256 != spec.dockerfile_sha256:
                raise BadRequest("the Dockerfile differs from the approved one")
            try:
                image = await build_image(self, spec, key, res)
            except BuildRefused as e:
                raise BadRequest(str(e)) from None
            res.image, res.pin = image, f"{res.pin}+image:{image}"
        finally:
            res.artifact = None
            with contextlib.suppress(DockerError):
                await self.docker.volume_remove(B.artifact_volume(self.s, key))

    async def sandbox(self, spec: SandboxSpec) -> SandboxResult:
        """``connectors_test``: one run at a time per orchestrator, no network (ADR 0057)."""
        from selfmcp_orchestrator.build import sandbox_run

        async with self.sandbox_sem:
            return await sandbox_run(self, spec)

    async def drop_artifact(self, key: str) -> None:
        if any(r.spec.artifact == key and r.state not in ("stopped", "error")
               for r in self.runners.values()):
            raise Conflict("artifact is in use by a runner")
        await self.docker.volume_remove(B.artifact_volume(self.s, key))
