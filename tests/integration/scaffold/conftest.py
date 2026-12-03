"""Real-Docker rig for the M4 scaffold sandbox and Dockerfile builds (ADR 0057).

Skipped unless Docker answers. Builds the scaffold sandbox images when missing (from the
runner images, which are built too when missing; set SELFMCP_TEST_REBUILD=1 to rebuild),
and for builds a runner image of this tree under a per-session tag. Everything this session
creates carries a random prefix and is removed at the end. Never touches the selfmcp-demo /
selfmcp-local projects or the selfmcp-app image.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from selfmcp_orchestrator.config import Settings
from selfmcp_orchestrator.docker import Docker
from selfmcp_orchestrator.engine import Orchestrator

ROOT = Path(__file__).resolve().parents[3]
IMAGES = {  # tag -> (dockerfile, build args)
    "selfmcp-runner-python:dev": ("runner-python.Dockerfile", []),
    "selfmcp-runner-node:dev": ("runner-node.Dockerfile", []),
    "selfmcp-egress-proxy:dev": ("egress-proxy.Dockerfile", []),
    "selfmcp-scaffold-python:dev": ("scaffold-python.Dockerfile", []),
    "selfmcp-scaffold-node:dev": ("scaffold-node.Dockerfile", []),
}
REGISTRIES_NET = "selfmcp-registries"
REGISTRIES_SUBNET = "10.215.88.0/24"
OCI_PUSH = "localhost:15500"      # the test registry as the host daemon sees it
OCI_INNER = "oci-registry:5000"   # ... and as containers on selfmcp-registries see it
APP_UID = 10001


def sh(*args: str, check: bool = True, input: bytes | None = None) -> str:
    r = subprocess.run(list(args), capture_output=True, check=False, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args[:4]} failed: {r.stderr.decode()[-800:]}")
    return r.stdout.decode()


def docker_socket() -> str | None:
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        return host[len("unix://"):]
    for p in ("/var/run/docker.sock", str(Path.home() / ".docker/run/docker.sock")):
        if os.path.exists(p):
            return p
    return None


def registries_up() -> bool:
    return subprocess.run(["docker", "network", "inspect", REGISTRIES_NET],
                          capture_output=True).returncode == 0


def ensure_image(tag: str, dockerfile: str, *extra: str) -> None:
    have = subprocess.run(["docker", "image", "inspect", tag], capture_output=True)
    if have.returncode != 0 or os.environ.get("SELFMCP_TEST_REBUILD") == "1":
        sh("docker", "build", "-q", "-f", str(ROOT / "deploy/images" / dockerfile),
           *extra, "-t", tag, str(ROOT))


def cleanup(prefix: str) -> None:
    ids = sh("docker", "ps", "-aq", "--filter", f"label=selfmcp.prefix={prefix}", check=False)
    ids += sh("docker", "ps", "-aq", "--filter", f"name={prefix}-", check=False)
    if ids.split():
        sh("docker", "rm", "-f", *sorted(set(ids.split())), check=False)
    nets = sh("docker", "network", "ls", "-q", "--filter", f"name={prefix}-", check=False)
    if nets.split():
        sh("docker", "network", "rm", *nets.split(), check=False)
    vols = sh("docker", "volume", "ls", "-q", "--filter", f"name={prefix}-", check=False)
    for v in sorted(vols.split(), key=lambda v: (v.endswith("bridge-sockets"), v)):
        sh("docker", "volume", "rm", "-f", v, check=False)
    imgs = sh("docker", "images", "-q", "--filter", f"reference=*:{prefix}*", check=False)
    imgs += sh("docker", "images", "-q", "--filter", f"reference=*/*:{prefix}*", check=False)
    imgs += sh("docker", "images", "-q", "--filter", f"reference=*/*/*:{prefix}*", check=False)
    imgs += sh("docker", "images", "-q", "--filter", f"label=selfmcp.test={prefix}",
               check=False)
    if imgs.split():
        sh("docker", "rmi", "-f", *sorted(set(imgs.split())), check=False)


@dataclass
class Rig:
    prefix: str
    settings: Settings


@pytest.fixture(scope="session")
def rig() -> Iterator[Rig]:
    sock = docker_socket()
    if not sock or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker is not available")
    try:
        for tag, (dockerfile, extra) in IMAGES.items():
            ensure_image(tag, dockerfile, *extra)
    except RuntimeError as e:  # first build needs PyPI / base images once
        pytest.skip(f"cannot build test images: {str(e)[-200:]}")
    prefix = "selfmcp-s" + secrets.token_hex(3)
    sh("docker", "volume", "create", f"{prefix}-data")
    extra, private, hosts = (), (), ("pypi.org",)
    if registries_up():
        extra, private = (REGISTRIES_NET,), (REGISTRIES_SUBNET,)
        hosts += (OCI_INNER, "verdaccio:4873", "pypiserver:8080")
    s = Settings(token="x" * 32, docker_socket=sock, prefix=prefix,
                 sockets_volume=f"{prefix}-bridge-sockets",
                 policy_volume=f"{prefix}-egress-policy", trash_volume=f"{prefix}-data",
                 allow_legacy_engine=True, service_budget_mb=200, tick_s=3600,
                 egress_extra_networks=extra, egress_allow_private=private,
                 install_hosts=hosts, oci_registries=(OCI_PUSH,), stop_timeout_s=5,
                 build_insecure_registries=(OCI_INNER,), build_timeout_s=300)
    try:
        yield Rig(prefix, s)
    finally:
        cleanup(prefix)


@pytest.fixture
async def engine(rig: Rig) -> AsyncIterator[Orchestrator]:
    o = Orchestrator(rig.settings, Docker(rig.settings.docker_socket))
    await o.startup(ticker=False)
    try:
        yield o
    finally:
        for r in list(o.runners.values()):
            if r.state not in ("stopped", "error", "needs_start"):
                await o.stop(r.spec.instance)
        await o.shutdown()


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


def bridge_requests(rig: Rig, instance: str, reqs: list[dict[str, Any]]) -> list[Any]:
    out = sh("docker", "run", "--rm", "--network", "none", "--user", f"{APP_UID}:{APP_UID}",
             "--label", f"selfmcp.prefix={rig.prefix}",
             "-v", f"{rig.settings.sockets_volume}:/s:ro", "--entrypoint", "python3",
             "selfmcp-runner-python:dev", "-c", CLIENT, json.dumps(reqs),
             f"/s/{instance}/bridge.sock")
    return list(json.loads(out))


async def call_tool(rig: Rig, instance: str, token: str, tool: str, **args: Any) -> Any:
    for _ in range(40):
        try:
            ok = bridge_requests(rig, instance, [{"method": "GET", "path": "/healthz",
                                                  "token": token}])[0]["status"] == 200
        except RuntimeError:
            ok = False
        if ok:
            break
        await asyncio.sleep(0.25)
    res = bridge_requests(rig, instance, [{
        "method": "POST", "path": "/mcp", "token": token,
        "body": {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": tool, "arguments": args}}}])[0]
    assert res["status"] == 200, res
    return res["body"]["result"]["content"][0]["text"]
