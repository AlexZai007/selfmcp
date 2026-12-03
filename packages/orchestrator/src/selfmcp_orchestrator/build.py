"""M4 build path and scaffold sandbox (ARCH §4.8, §4.14; ADR 0020 #15/#36/#38, ADR 0057).

Dockerfile builds: the install container first fetches the source into an artifact volume
and reports the Dockerfile (the owner reads it before approving). An approved build runs
**rootless BuildKit** (``buildctl-daemonless.sh``) as uid 1000 with every capability dropped
except SETUID/SETGID (``newuidmap`` for its user namespace) and seccomp/AppArmor unconfined
(user namespaces need them). It reads the context read-only, reaches only the hosts of the
build (base-image registries) through the egress proxy, and writes a ``docker`` tarball
into a fresh volume that the orchestrator loads into the engine. The result is pinned by
Docker image id and must be built on a SelfMCP runner base (it carries the bridge).

Sandbox: one-shot container from the language's sandbox image, network ``none``, uid
10001, 256 MB, at most 120 s; the project is copied in as a sanitised tarball.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import io
import os
import secrets
import tarfile
import tempfile
import time
from typing import TYPE_CHECKING, Any

from selfmcp_orchestrator import bodies as B
from selfmcp_orchestrator.docker import DockerError, tar_of
from selfmcp_orchestrator.models import (
    IMAGE_ID_RE,
    InstallResult,
    InstallSpec,
    SandboxResult,
    SandboxSpec,
)

if TYPE_CHECKING:
    from selfmcp_orchestrator.engine import Orchestrator

BUILDKIT_UID = 1000  # the user of moby/buildkit:*-rootless
BUILD_CONFIG = "/home/user/.config/buildkit/buildkitd.toml"
SANDBOX_W = "/opt/scaffold/w"
SANDBOX_LOG_MAX = 20_000
SANDBOX_FILES_MAX = 400
SANDBOX_BYTES_MAX = 6 * 1024 * 1024


class BuildRefused(Exception):
    """Raised as the engine's BadRequest by the caller."""


# ------------------------------------------------------------------ bodies (pure)

def buildkitd_toml(insecure: tuple[str, ...]) -> str:
    lines = []
    for host in insecure:
        lines += [f'[registry."{host}"]', "  http = true", "  insecure = true", ""]
    return "\n".join(lines) + "\n"


def build_cmd(spec: InstallSpec, image_name: str) -> list[str]:
    cmd = ["build", "--frontend", "dockerfile.v0",
           "--local", "context=/ctx/src", "--local", "dockerfile=/ctx/src",
           "--opt", f"filename={spec.dockerfile}",
           "--output", f"type=docker,name={image_name},dest=/out/image.tar"]
    if spec.build_target:
        cmd += ["--opt", f"target={spec.build_target}"]
    for k, v in sorted(spec.build_args.items()):
        cmd += ["--opt", f"build-arg:{k}={v}"]
    return cmd


def build_body(s: Any, spec: InstallSpec, *, artifact: str, out_volume: str, network: str,
               proxy_ip: str | None, build_id: str, image_name: str) -> dict[str, Any]:
    env = {"HOME": "/home/user",
           "BUILDKITD_FLAGS": f"--oci-worker-no-process-sandbox --config {BUILD_CONFIG}"}
    if proxy_ip:
        env.update(B.proxy_env(proxy_ip))
        env.pop("NODE_USE_ENV_PROXY", None)
    mem = s.build_memory_mb * 1024 * 1024
    host: dict[str, Any] = {
        "NetworkMode": network,
        "ReadonlyRootfs": False,  # BuildKit's own state; one-shot, removed after
        "CapDrop": ["ALL"],
        # newuidmap/newgidmap set up BuildKit's user namespace; nothing else is granted.
        "CapAdd": ["SETUID", "SETGID"],
        "SecurityOpt": ["seccomp=unconfined", "apparmor=unconfined"],
        "Init": True,
        "PidsLimit": 1024,
        "Memory": mem,
        "MemorySwap": mem,
        "NanoCpus": int(1e9),
        "Tmpfs": {B.TMP: "rw,nosuid,nodev,size=256m,mode=1777"},
        "Mounts": [
            {"Type": "volume", "Source": B.artifact_volume(s, artifact), "Target": "/ctx",
             "ReadOnly": True},
            {"Type": "volume", "Source": out_volume, "Target": "/out"},
        ],
        "Dns": [s.unreachable_dns],
        "RestartPolicy": {"Name": "no"},
        "LogConfig": B.LOG_CONFIG,
    }
    return {"Image": s.buildkit_image, "User": f"{BUILDKIT_UID}:{BUILDKIT_UID}",
            "Entrypoint": ["buildctl-daemonless.sh"], "Cmd": build_cmd(spec, image_name),
            "Env": [f"{k}={v}" for k, v in env.items()],
            "Labels": B.labels(s, "build", **{B.CONNECTOR: spec.connector,
                                              "selfmcp.build": build_id,
                                              "selfmcp.approval": spec.build_approval or ""}),
            "HostConfig": host}


def sandbox_image(s: Any, language: str) -> str:
    return str(s.scaffold_node_image if language == "node" else s.scaffold_python_image)


def sandbox_cmd(language: str) -> list[str]:
    if language == "node":
        return ["node", "--test"]
    return ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o",
            "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function",
            "--rootdir", SANDBOX_W]


def sandbox_body(s: Any, spec: SandboxSpec, run_id: str) -> dict[str, Any]:
    mem = spec.memory_mb * 1024 * 1024
    env = {"HOME": B.HOME, "PYTHONPATH": f"{SANDBOX_W}/src", "PYTHONDONTWRITEBYTECODE": "1",
           "NODE_OPTIONS": "", "CI": "1"}
    host: dict[str, Any] = {
        "NetworkMode": "none",  # no network at all (ADR 0020 #15)
        "ReadonlyRootfs": False,  # one-shot; the project is copied in before start
        "CapDrop": ["ALL"],
        "SecurityOpt": list(B.BASE_SECURITY),
        "Init": True,
        "PidsLimit": 256,
        "Memory": mem,
        "MemorySwap": mem,
        "NanoCpus": int(1e9),
        "Tmpfs": B.tmpfs(64),
        "Dns": [s.unreachable_dns],
        "RestartPolicy": {"Name": "no"},
        "LogConfig": B.LOG_CONFIG,
    }
    if s.runtime:
        host["Runtime"] = s.runtime
    return {"Image": sandbox_image(s, spec.language),
            "User": f"{B.CONNECTOR_UID}:{B.CONNECTOR_UID}", "WorkingDir": SANDBOX_W,
            "Entrypoint": sandbox_cmd(spec.language), "Cmd": [],
            "Env": [f"{k}={v}" for k, v in env.items()], "NetworkDisabled": True,
            "Labels": B.labels(s, "sandbox", **{"selfmcp.sandbox": run_id}),
            "HostConfig": host}


def sanitize_project(source_gz: bytes) -> bytes:
    """Re-pack a project tarball for the sandbox: regular files and directories only, no
    absolute paths, no ``..``, owner 10001, under ``opt/scaffold/w``. Raises ValueError."""
    try:
        raw = gzip.decompress(source_gz)
    except OSError:
        raw = source_gz
    out = io.BytesIO()
    files = total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as src, \
            tarfile.open(fileobj=out, mode="w") as dst:
        for m in src.getmembers():
            name = m.name.lstrip("./") if m.name.startswith("./") else m.name
            parts = name.split("/")
            if not name or name.startswith("/") or ".." in parts or "\\" in name:
                raise ValueError(f"bad path in project: {name[:100]!r}")
            if m.isdir():
                continue
            if not m.isfile():
                raise ValueError(f"only regular files are allowed: {name[:100]!r}")
            files += 1
            total += m.size
            if files > SANDBOX_FILES_MAX or total > SANDBOX_BYTES_MAX:
                raise ValueError("project too large for the sandbox")
            fh = src.extractfile(m)
            data = fh.read() if fh else b""
            info = tarfile.TarInfo(f"{SANDBOX_W.lstrip('/')}/{name}")
            info.size, info.mode = len(data), 0o644
            info.uid = info.gid = B.CONNECTOR_UID
            dst.addfile(info, io.BytesIO(data))
    return out.getvalue()


# ------------------------------------------------------------------ engine steps

async def sandbox_run(o: Orchestrator, spec: SandboxSpec) -> SandboxResult:
    data = base64.b64decode(spec.source_b64)
    if hashlib.sha256(data).hexdigest() != spec.source_sha256:
        return SandboxResult(status="error", log="project tarball digest mismatch")
    try:
        tar = sanitize_project(data)
    except (ValueError, tarfile.TarError) as e:
        return SandboxResult(status="error", log=f"project refused: {e}")
    run_id = secrets.token_hex(6)
    body = sandbox_body(o.s, spec, run_id)
    t0 = time.monotonic()
    try:
        code, out, err = await o.docker.run_to_end(o.s.name("sbx", run_id), body,
                                                   float(spec.timeout_s), archive=("/", tar))
    except DockerError as e:
        return SandboxResult(status="error", log=f"sandbox failed: {e.message[:300]}")
    ms = int((time.monotonic() - t0) * 1000)
    text = (out + err).decode(errors="replace")
    log = o.scrubber.scrub("sandbox", text)[-SANDBOX_LOG_MAX:]
    if code == 124:
        return SandboxResult(status="timeout", log=log, duration_ms=ms, exit_code=code)
    if code == 137:
        return SandboxResult(status="error", log=log + "\n(killed: out of memory)",
                             duration_ms=ms, exit_code=code)
    return SandboxResult(status="passed" if code == 0 else "failed", log=log,
                         duration_ms=ms, exit_code=code)


def _extract_inner(archive_path: str, member: str, dest: str) -> None:
    with tarfile.open(archive_path, mode="r:") as tar:
        m = next((x for x in tar.getmembers() if x.name.rsplit("/", 1)[-1] == member), None)
        if m is None or not m.isfile():
            raise BuildRefused("BuildKit produced no image")
        fh = tar.extractfile(m)
        assert fh is not None
        with open(dest, "wb") as out:
            while chunk := fh.read(1 << 20):
                out.write(chunk)


async def build_image(o: Orchestrator, spec: InstallSpec, artifact: str,
                      res: InstallResult) -> str:
    """Run rootless BuildKit over the fetched source; returns the loaded image id."""
    s = o.s
    bid = res.id.removeprefix("i_")
    out_vol = s.name("bout", bid)
    net = s.name("bd", bid)
    image_name = f"selfmcp-build/{spec.connector}:{bid}"
    await o.docker.volume_create(out_vol, B.labels(s, "build-out", **{"selfmcp.build": bid}))
    cid: str | None = None
    rule_key = "b_" + bid
    hosts = tuple(spec.build_hosts)
    try:
        await o._helper(["prep", "/v", str(BUILDKIT_UID), "0755"],
                        [{"Type": "volume", "Source": out_vol, "Target": "/v"}])
        proxy_ip: str | None = None
        network = "none"
        if hosts:
            subnet = await o._create_network(net, "allow", rule_key)
            assert subnet
            proxy_ip = await o._attach_proxy(net)
            from selfmcp_orchestrator.egress import ProxyRule

            o.proxy_rules[rule_key] = ProxyRule(subnet, rule_key, hosts)
            await o._write_policy()
            assert o.firewall
            await o._firewall_applied(rule_key, o.firewall.write(rule_key, subnet, ()))
            network = net
        body = build_body(s, spec, artifact=artifact, out_volume=out_vol, network=network,
                          proxy_ip=proxy_ip, build_id=bid, image_name=image_name)
        cid = await o.docker.create(s.name("build", bid), body)
        cfg = buildkitd_toml(tuple(s.build_insecure_registries)).encode()
        await o.docker.put_archive(cid, "/", tar_of({BUILD_CONFIG.lstrip("/"): cfg},
                                                    uid=BUILDKIT_UID))
        await o.docker.start(cid)
        try:
            code = await asyncio.wait_for(o.docker.wait(cid, s.build_timeout_s),
                                          s.build_timeout_s)
        except TimeoutError:
            await o.docker.kill(cid)
            code = 124
        out, err = await o.docker.logs(cid, tail=400)
        log = o.scrubber.scrub(spec.connector, (out + err).decode(errors="replace"))
        res.log = (res.log + "\n--- build ---\n" + log)[-8192:]
        if code == 124:
            raise BuildRefused(f"build timed out after {s.build_timeout_s:.0f} s")
        if code != 0:
            raise BuildRefused(f"build failed (exit {code})")
        with tempfile.TemporaryDirectory(prefix="selfmcp-build-") as tmp:
            outer, inner = os.path.join(tmp, "out.tar"), os.path.join(tmp, "image.tar")
            await o.docker.archive_to_file(cid, "/out/image.tar", outer,
                                           max_bytes=s.build_image_max_mb * 1024 * 1024)
            await asyncio.to_thread(_extract_inner, outer, "image.tar", inner)
            loaded = await o.docker.image_load(inner)
        info = await o.docker.image_inspect(loaded)
        if info is None:
            raise BuildRefused("the built image was not loaded")
        image_id = str(info.get("Id", ""))
        if not IMAGE_ID_RE.match(image_id):
            raise BuildRefused("the built image has no id")
        labels = (info.get("Config") or {}).get("Labels") or {}
        if labels.get(B.RUNNER_BASE_LABEL) not in ("python", "node"):
            with contextlib.suppress(DockerError):
                await o.docker.image_remove(image_id)
            raise BuildRefused("the Dockerfile must start FROM a SelfMCP runner base image "
                               "(it carries the bridge)")
        return image_id
    finally:
        if cid is not None:
            with contextlib.suppress(DockerError):
                await o.docker.remove(cid)
        if rule_key in o.proxy_rules:
            o.proxy_rules.pop(rule_key, None)
            assert o.firewall
            o.firewall.remove(rule_key)
            with contextlib.suppress(DockerError, Exception):
                await o._write_policy()
            with contextlib.suppress(DockerError):
                await o.docker.network_disconnect(net, s.name("egress-proxy"))
                await o.docker.network_remove(net)
        with contextlib.suppress(DockerError):
            await o.docker.volume_remove(out_vol)
