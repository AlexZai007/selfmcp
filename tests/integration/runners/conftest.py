"""Real-Docker runner tests: the orchestrator engine runs in-process against the local daemon.

Skipped unless Docker answers. Images are built from deploy/images/ when missing (set
SELFMCP_TEST_REBUILD=1 to rebuild). Everything this session creates carries a random prefix
and is removed at the end; nothing else on the daemon is touched.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import secrets
import subprocess
import tarfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from selfmcp_orchestrator.config import Settings
from selfmcp_orchestrator.docker import Docker
from selfmcp_orchestrator.engine import Orchestrator
from selfmcp_orchestrator.models import InstallSpec, RunSpec
from selfmcp_orchestrator.testing import FakeClock

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = Path(__file__).parent / "fixture_connector"
IMAGES = {
    "selfmcp-runner-python:dev": ("runner-python.Dockerfile", []),
    "selfmcp-runner-node:dev": ("runner-node.Dockerfile", []),
    "selfmcp-egress-proxy:dev": ("egress-proxy.Dockerfile", []),
}
# another session's run may hold the default range: the bed then tries the next ones
# (10.215.77-86.0/24, never the registries range); the env var pins one.
UPSTREAM_SUBNET = os.environ.get("SELFMCP_TEST_UPSTREAM_SUBNET", "10.215.77.0/24")
UPSTREAM_FALLBACKS = tuple(f"10.215.{n}.0/24" for n in range(78, 87))
APP_UID = 10001  # the app image's user
REGISTRIES_NET = "selfmcp-registries"     # deploy/compose.test.yaml --profile registries
REGISTRIES_SUBNET = "10.215.88.0/24"
REGISTRY_HOSTS = ("verdaccio:4873", "pypiserver:8080", "gitsrv:8000")
OCI_REGISTRY = "localhost:15500"


def _sources_hash() -> str:
    h = hashlib.sha256()
    for root in (ROOT / "packages/bridge/src", ROOT / "packages/egress-proxy/src",
                 ROOT / "deploy/images"):
        for p in sorted(root.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                h.update(str(p.relative_to(ROOT)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()[:16]


def registries_up() -> bool:
    return subprocess.run(["docker", "network", "inspect", REGISTRIES_NET],
                          capture_output=True).returncode == 0


def docker_socket() -> str | None:
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        return host[len("unix://"):]
    for p in ("/var/run/docker.sock", str(Path.home() / ".docker/run/docker.sock")):
        if os.path.exists(p):
            return p
    return None


def sh(*args: str, check: bool = True, input: bytes | None = None,
       cwd: Path | None = None) -> str:
    r = subprocess.run(list(args), capture_output=True, check=False, input=input, cwd=cwd)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args[:4]} failed: {r.stderr.decode()[-800:]}")
    return r.stdout.decode()


@dataclass
class Bed:
    prefix: str
    settings: Settings
    artifact: str
    web: str  # upstream host name reachable only through the egress proxy

    def spec(self, instance: str, **kw: Any) -> RunSpec:
        base = {"instance": instance, "connector": "probe", "runtime": "python",
                "artifact": self.artifact, "command": ["python", "/app/src/probe_server.py"],
                "limits": {"memory_mb": 64, "cpus": 0.5, "pids": 64}}
        base.update(kw)
        return RunSpec.model_validate(base)


def _tarball(src: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted(src.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                tar.add(p, arcname=str(p.relative_to(src)))
    return buf.getvalue()


def create_upstream_network(name: str, prefix: str) -> str:
    pinned = "SELFMCP_TEST_UPSTREAM_SUBNET" in os.environ
    for subnet in (UPSTREAM_SUBNET,) + (() if pinned else UPSTREAM_FALLBACKS):
        res = subprocess.run(["docker", "network", "create", "--subnet", subnet, "--label",
                              f"selfmcp.prefix={prefix}", name], capture_output=True, text=True)
        if res.returncode == 0:
            return subnet
        if "overlaps" not in res.stderr:
            raise RuntimeError(f"docker network create {name}: {res.stderr.strip()}")
    raise RuntimeError("no free upstream subnet; set SELFMCP_TEST_UPSTREAM_SUBNET")


@pytest.fixture(scope="session")
def bed() -> Iterator[Bed]:
    sock = docker_socket()
    if not sock or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker is not available")
    src = _sources_hash()
    for image, (dockerfile, _) in IMAGES.items():
        have = subprocess.run(["docker", "image", "inspect", "--format",
                               '{{ index .Config.Labels "selfmcp.test.src" }}', image],
                              capture_output=True, text=True)
        if have.returncode != 0 or have.stdout.strip() != src \
                or os.environ.get("SELFMCP_TEST_REBUILD") == "1":
            # rebuilt whenever the bridge or the image files changed (a stale bridge in
            # an old image would test old code)
            sh("docker", "build", "-q", "-f", str(ROOT / "deploy/images" / dockerfile),
               "--label", f"selfmcp.test.src={src}", "-t", image, str(ROOT))
    prefix = "selfmcp-t" + secrets.token_hex(3)
    upstream = f"{prefix}-upstream"
    subnet = create_upstream_network(upstream, prefix)
    web = f"{prefix}-web"
    sh("docker", "run", "-d", "--name", web, "--network", upstream, "--label",
       f"selfmcp.prefix={prefix}", "--entrypoint", "python3", "selfmcp-runner-python:dev",
       "-m", "http.server", "8000", "--directory", "/usr/share/doc")
    sh("docker", "volume", "create", f"{prefix}-data")
    extra, private, hosts = (upstream,), (subnet,), ("pypi.org", "files.pythonhosted.org")
    if registries_up():
        extra += (REGISTRIES_NET,)
        private += (REGISTRIES_SUBNET,)
        hosts += REGISTRY_HOSTS
    s = Settings(token="x" * 32, docker_socket=sock, prefix=prefix,
                 sockets_volume=f"{prefix}-bridge-sockets",
                 policy_volume=f"{prefix}-egress-policy", trash_volume=f"{prefix}-data",
                 allow_legacy_engine=True, service_budget_mb=200, tick_s=3600,
                 egress_extra_networks=extra, egress_allow_private=private,
                 install_hosts=hosts, oci_registries=(OCI_REGISTRY,), stop_timeout_s=5)
    try:
        artifact = asyncio.run(_install_fixture(s))
        yield Bed(prefix, s, artifact, web)
    finally:
        cleanup(prefix)


async def _install_fixture(s: Settings) -> str:
    o = Orchestrator(s, Docker(s.docker_socket))
    await o.startup(ticker=False)
    try:
        tgz = _tarball(FIXTURE)
        r = await o.install(InstallSpec(kind="local", connector="probe", build="python",
                                        source_b64=base64.b64encode(tgz).decode(),
                                        source_sha256=hashlib.sha256(tgz).hexdigest()))
        res = await o.wait_install(r.id, 300)
        assert res.state == "done", (res.error, res.log)
        assert res.pin and res.pin.startswith("local:" + hashlib.sha256(tgz).hexdigest())
        assert res.artifact
        return res.artifact
    finally:
        await o.shutdown()


def cleanup(prefix: str) -> None:
    ids = sh("docker", "ps", "-aq", "--filter", f"label=selfmcp.prefix={prefix}", check=False)
    ids += sh("docker", "ps", "-aq", "--filter", f"name={prefix}-", check=False)
    if ids.split():
        sh("docker", "rm", "-f", *sorted(set(ids.split())), check=False)
    nets = sh("docker", "network", "ls", "-q", "--filter", f"name={prefix}-", check=False)
    if nets.split():
        sh("docker", "network", "rm", *nets.split(), check=False)
    vols = sh("docker", "volume", "ls", "-q", "--filter", f"name={prefix}-", check=False)
    # bind-backed bridge volumes first, then the shared volume they point into
    order = sorted(vols.split(), key=lambda v: (v.endswith("bridge-sockets"), v))
    for v in order:
        sh("docker", "volume", "rm", "-f", v, check=False)


@pytest.fixture
async def orch(bed: Bed) -> AsyncIterator[tuple[Orchestrator, FakeClock]]:
    clock = FakeClock()
    o = Orchestrator(bed.settings, Docker(bed.settings.docker_socket), clock=clock)
    await o.startup(ticker=False)
    try:
        yield o, clock
    finally:
        for r in list(o.runners.values()):
            if r.state not in ("stopped", "error", "needs_start"):
                await o.stop(r.spec.instance)
        await o.shutdown()


# ---------------------------------------------------------------- talking to the bridge
CLIENT = r"""
import http.client, json, socket, sys
class C(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("bridge", timeout=60); self.path = path
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX); self.sock.settimeout(60)
        self.sock.connect(self.path)
out = []
for req in json.loads(sys.argv[1]):
    c = C(sys.argv[2])
    body = json.dumps(req["body"]).encode() if req.get("body") is not None else None
    c.request(req["method"], req["path"], body=body, headers={
        "Authorization": "Bearer " + req["token"], "Content-Type": "application/json"})
    r = c.getresponse(); data = r.read()
    try: data = json.loads(data)
    except ValueError: data = data.decode(errors="replace")
    out.append({"status": r.status, "body": data})
print(json.dumps(out))
"""


def bridge_requests(bed: Bed, instance: str, reqs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run requests against an instance's bridge socket the way the app does: from another
    container that mounts the shared sockets volume (no network)."""
    out = sh("docker", "run", "--rm", "--network", "none", "--user", f"{APP_UID}:{APP_UID}",
             "--label", f"selfmcp.prefix={bed.prefix}",
             "-v", f"{bed.settings.sockets_volume}:/s:ro", "--entrypoint", "python3",
             "selfmcp-runner-python:dev", "-c", CLIENT, json.dumps(reqs),
             f"/s/{instance}/bridge.sock")
    return list(json.loads(out))


def call(bed: Bed, instance: str, token: str, tool: str, **args: Any) -> Any:
    res = bridge_requests(bed, instance, [{"method": "POST", "path": "/mcp", "token": token,
                                           "body": {"jsonrpc": "2.0", "id": 1,
                                                    "method": "tools/call",
                                                    "params": {"name": tool,
                                                               "arguments": args}}}])[0]
    assert res["status"] == 200, res
    text = res["body"]["result"]["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


async def wait_socket(bed: Bed, instance: str, token: str, tries: int = 40) -> None:
    for _ in range(tries):
        try:
            r = bridge_requests(bed, instance, [{"method": "GET", "path": "/healthz",
                                                 "token": token}])
        except RuntimeError:
            r = [{"status": 0}]
        if r[0]["status"] == 200:
            return
        await asyncio.sleep(0.25)
    raise AssertionError("bridge socket never came up")


# ---------------------------------------------------------------- WS-C4 fixtures as local sources
FIXTURES = ROOT / "connectors" / "_fixtures"
SDK_SRC = ROOT / "packages" / "connector-sdk" / "src"


def vendored_fixture(name: str, work: Path) -> tuple[dict[str, Any], bytes]:
    """(manifest, tarball) for a WS-C4 fixture, as a ``local`` source the install step can
    build offline: its package, the connector SDK and its locked dependencies (installed
    once from PyPI in a throwaway runner container) side by side at the tarball root.

    Stand-in for WS-C3's local-source packager: the fixtures' ``uv.lock`` names the SDK by a
    repo-relative path and the project itself (src layout) is not in ``uv export``, so the
    plain tarball of the folder does not build in the install container yet."""
    import yaml

    d = FIXTURES / name
    manifest = yaml.safe_load((d / "selfmcp.connector.yaml").read_text())
    req = sh("uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header",
             "--format", "requirements-txt", "--no-emit-package", "selfmcp-connector-sdk",
             cwd=d)
    (work / f"{name}.txt").write_text(req)
    site = work / f"{name}-site"
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{work}:/w", "--entrypoint", "uv",
                        "selfmcp-runner-python:dev", "pip", "install", "--quiet", "--no-cache",
                        "--only-binary", ":all:", "--python", "python3", "--target",
                        f"/w/{site.name}", "-r", f"/w/{name}.txt"],
                       capture_output=True, check=False)
    if r.returncode != 0:
        pytest.skip(f"cannot fetch {name}'s dependencies (needs PyPI once): "
                    f"{r.stderr.decode()[-200:]}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        roots = [(site, site), *((pkg, pkg.parent) for pkg in (d / "src").iterdir()),
                 *((pkg, pkg.parent) for pkg in SDK_SRC.iterdir())]
        for top, base in roots:
            for f in sorted(top.rglob("*")):
                rel = f.relative_to(base)
                if f.is_file() and "__pycache__" not in rel.parts and rel.parts[0] != "bin":
                    tar.add(f, arcname=str(rel))
        info = tarfile.TarInfo("requirements.txt")  # empty: everything is vendored
        tar.addfile(info, io.BytesIO(b""))
    return manifest, buf.getvalue()


async def install_local(o: Orchestrator, connector: str, tgz: bytes) -> str:
    r = await o.install(InstallSpec(kind="local", connector=connector, build="python",
                                    source_b64=base64.b64encode(tgz).decode(),
                                    source_sha256=hashlib.sha256(tgz).hexdigest()))
    res = await o.wait_install(r.id, 300)
    assert res.state == "done" and res.artifact, (res.error, res.log)
    return res.artifact


_INITIALIZED: set[str] = set()


def mcp_call(bed: Bed, instance: str, token: str, tool: str, **args: Any) -> Any:
    """tools/call; the first call per bridge token runs initialize -> initialized, as a real
    MCP SDK server requires (once per child process)."""
    reqs: list[dict[str, Any]] = []
    if token not in _INITIALIZED:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "runner-test", "version": "0"}}}
        reqs += [{"method": "POST", "path": "/mcp", "token": token, "body": init},
                 {"method": "POST", "path": "/mcp", "token": token,
                  "body": {"jsonrpc": "2.0", "method": "notifications/initialized"}}]
    reqs.append({"method": "POST", "path": "/mcp", "token": token,
                 "body": {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": tool, "arguments": args}}})
    res = bridge_requests(bed, instance, reqs)
    assert all(r["status"] in (200, 202) for r in res) and res[-1]["status"] == 200, res
    _INITIALIZED.add(token)
    result = res[-1]["body"].get("result")
    assert result is not None, res[-1]
    assert not result.get("isError"), result
    if "structuredContent" in result:
        sc = result["structuredContent"]
        return sc.get("result", sc) if isinstance(sc, dict) and len(sc) == 1 else sc
    return json.loads(result["content"][0]["text"])
