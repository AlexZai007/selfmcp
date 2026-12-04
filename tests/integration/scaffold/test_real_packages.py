"""Real npm/PyPI MCP packages from the local test registries (PLAN M4, ADR 0020 #9,
ADR 0057): each curated entry's locked tree, vendored by ``vendor_real.py fetch`` (owner-run,
network) and published into verdaccio/pypiserver, installs through the orchestrator with
its lock (``npm ci`` / ``uv pip --require-hashes``, no install scripts, egress = the local
registry only), runs under its 160 MB limit and answers ``tools/list`` with the tools its
catalog record lists. No network at test time.

``test_vendored_pipeline`` proves the same path on a synthetic two-package tree (root with
a dependency and a bin / console script), so it runs without the owner's download. Needs
`docker compose -f deploy/compose.test.yaml --profile registries up -d`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from selfmcp_orchestrator import bodies as B
from selfmcp_orchestrator.engine import Orchestrator
from selfmcp_orchestrator.mapping import run_spec
from selfmcp_orchestrator.models import InstallSpec, RunSpec
from selfmcp_server.connectors.module import curated_lock_files
from selfmcp_server.connectors.runner import PROTOCOL_VERSION, install_spec

from . import vendor_real as V
from .conftest import Rig, bridge_requests, registries_up, sh

pytestmark = [pytest.mark.m4, pytest.mark.scaffold, pytest.mark.runners,
              pytest.mark.registries]
NPM_INNER = "http://verdaccio:4873/"
PYPI_INNER = "http://pypiserver:8080/simple/"
LIMIT_MB = 160


@pytest.fixture(autouse=True)
def _need_registries() -> None:
    if not registries_up():
        pytest.skip("registries profile is not running")


# ------------------------------------------------------------------ helpers

def prod_install_spec(manifest: dict[str, Any], files: dict[str, str]) -> InstallSpec:
    """Production ``runner.install_spec`` unchanged; only the registry base URL points at
    the local test registry (what an operator mirror setting does)."""
    eco = manifest["source"]["kind"]
    src = {**manifest["source"],
           "registry_base_url": NPM_INNER if eco == "npm" else PYPI_INNER}
    return InstallSpec.model_validate(
        install_spec({**manifest, "source": src}, None, files))  # type: ignore[arg-type]


def prod_run_spec(manifest: dict[str, Any], instance: str, artifact: str,
                  launcher: str | None) -> RunSpec:
    """Production ``mapping.run_spec`` with the install's launcher; only egress is
    overridden (``tools/list`` needs no network, and the test has none)."""
    return run_spec({**manifest, "network": {"egress": "none"}}, instance=instance,
                    artifact=artifact, launcher=launcher)


def tools_list(rig: Rig, instance: str, token: str) -> list[str]:
    """The hub's handshake (``RunnerConnectors._initialize``: initialize -> initialized),
    then ``tools/list``; SDK stdio servers refuse requests before it."""
    def post(body: dict[str, Any]) -> dict[str, Any]:
        return {"method": "POST", "path": "/mcp", "token": token, "body": body}

    init = post({"jsonrpc": "2.0", "id": "i1", "method": "initialize",
                 "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                            "clientInfo": {"name": "selfmcp-hub", "version": "0"}}})
    initialized = post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    listing = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    ready = False
    for _ in range(80):
        try:
            if not ready:
                first = bridge_requests(rig, instance, [init])[0]
                ready = first["status"] == 200 and "result" in first["body"]
                if ready:
                    bridge_requests(rig, instance, [initialized])
            res = bridge_requests(rig, instance, [listing])[0] if ready else first
        except RuntimeError:
            res = {"status": 0}
        if res["status"] == 200 and "result" in res["body"]:
            return sorted(t["name"] for t in res["body"]["result"]["tools"])
        subprocess.run(["sleep", "0.25"], check=False)
    cid = sh("docker", "ps", "-aq", "--filter", f"label=selfmcp.prefix={rig.prefix}",
             "--filter", f"label=selfmcp.instance={instance}", check=False).split()
    logs = subprocess.run(["docker", "logs", "--tail", "40", cid[0]], capture_output=True,
                          text=True, check=False) if cid else None
    tail = (logs.stdout + logs.stderr)[-3000:] if logs else "no container"
    raise AssertionError(f"{instance}: no tools/list answer: {res}\n{tail}")


def memory_mb(rig: Rig, instance: str) -> tuple[float, float]:
    cid = sh("docker", "ps", "-q", "--filter", f"label=selfmcp.prefix={rig.prefix}",
             "--filter", f"label=selfmcp.instance={instance}").split()[0]
    used, limit = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}",
                     cid).split("/")

    def mb(v: str) -> float:
        num, unit = re.match(r"([\d.]+)\s*([KMG]i?B|B)", v.strip()).groups()  # type: ignore[union-attr]
        return float(num) * {"B": 1 / 2**20, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024,
                             "kB": 1 / 1024, "MB": 1, "GB": 1024}[unit]

    return mb(used), mb(limit)


async def install_and_list(o: Orchestrator, rig: Rig, manifest: dict[str, Any],
                           files: dict[str, str], vendored: dict[str, Any]) -> list[str]:
    spec = prod_install_spec(manifest, files)
    assert not spec.allow_scripts and spec.files == files
    res = await o.wait_install((await o.install(spec)).id, 600)
    assert res.state == "done", (res.error, res.log[-3000:])
    assert res.lock_sha256 and res.artifact
    names = list(vendored.get("bin") or {}) or list(vendored.get("scripts") or [])
    if not (manifest.get("entrypoint") or {}).get("command"):
        assert res.launcher in names, (res.launcher, names)
    instance = f"real{secrets.token_hex(3)}"
    await seed_volumes(o, rig, manifest, instance)
    st = await o.ensure(prod_run_spec(manifest, instance, res.artifact, res.launcher))
    try:
        listed = tools_list(rig, instance, st.app_token)
        used, limit = memory_mb(rig, instance)
        V.CACHE.mkdir(parents=True, exist_ok=True)
        with (V.CACHE / "runs.jsonl").open("a") as f:  # evidence for the ADR, git-ignored
            f.write(json.dumps({"id": manifest["id"], "used_mib": round(used, 1),
                                "limit_mib": round(limit, 1)}) + "\n")
        assert limit <= LIMIT_MB + 1 and used < LIMIT_MB, (used, limit)
        host = container_config(rig, instance)
        assert host["ReadonlyRootfs"] is True
        assert 0 < host["Memory"] <= LIMIT_MB * 2**20, host["Memory"]
        return listed
    finally:
        await o.stop(instance)
        await o.drop_artifact(res.artifact)


# What the owner puts into a fresh volume before the first start: ``mcp-server-git``
# exits unless ``--repository`` is a git repository (an empty volume is not).
SEEDS = {("git", "repo"): ["git", "init", "-q", "-b", "main", "/v"]}


async def seed_volumes(o: Orchestrator, rig: Rig, manifest: dict[str, Any],
                       instance: str) -> None:
    for v in manifest.get("volumes") or []:
        cmd = SEEDS.get((manifest["id"], v["name"]))
        if cmd is None:
            continue
        await o._ensure_conn_volume(instance, v["name"], v.get("size_mb", 200))
        sh("docker", "run", "--rm", "--network", "none", "--user",
           f"{B.CONNECTOR_UID}:{B.CONNECTOR_UID}", "--label", f"selfmcp.prefix={rig.prefix}",
           "-v", f"{B.conn_volume(rig.settings, instance, v['name'])}:/v",
           "--entrypoint", cmd[0], "selfmcp-runner-python:dev", *cmd[1:])


def container_config(rig: Rig, instance: str) -> dict[str, Any]:
    cid = sh("docker", "ps", "-q", "--filter", f"label=selfmcp.prefix={rig.prefix}",
             "--filter", f"label=selfmcp.instance={instance}").split()[0]
    return dict(json.loads(sh("docker", "inspect", cid))[0]["HostConfig"])


# ------------------------------------------------------------------ synthetic tree

NODE_SERVER = """#!/usr/bin/env node
const dep = require("selfmcp-vendor-dep");
const rl = require("readline").createInterface({ input: process.stdin });
const send = (m) => process.stdout.write(JSON.stringify(m) + "\\n");
rl.on("line", (line) => {
  const msg = JSON.parse(line);
  if (msg.method === "initialize") {
    send({ jsonrpc: "2.0", id: msg.id, result: { protocolVersion: "2025-06-18",
      capabilities: { tools: {} }, serverInfo: { name: "vendored", version: "1" } } });
  } else if (msg.method === "tools/list") {
    send({ jsonrpc: "2.0", id: msg.id, result: { tools: dep.tools.map((name) => ({
      name, inputSchema: { type: "object" } })) } });
  } else if (msg.id !== undefined) {
    send({ jsonrpc: "2.0", id: msg.id, error: { code: -32601, message: "no" } });
  }
});
"""
PY_SERVER = """import json, sys
from selfmcp_vendor_dep import TOOLS


def main():
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "vendored", "version": "1"}}
        elif msg.get("method") == "tools/list":
            res = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in TOOLS]}
        elif "id" in msg:
            res = None
        else:
            continue
        out = {"jsonrpc": "2.0", "id": msg["id"]}
        out.update({"result": res} if res is not None else
                   {"error": {"code": -32601, "message": "no"}})
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
"""


def npm_pkg(name: str, version: str, files: dict[str, str], **extra: Any) -> bytes:
    pkg = {"name": name, "version": version, "license": "MIT", **extra}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, text in {"package.json": json.dumps(pkg), **files}.items():
            data = text.encode()
            info = tarfile.TarInfo(f"package/{path}")
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def py_wheel(name: str, version: str, modules: dict[str, str], requires: str = "",
             scripts: str = "") -> tuple[str, bytes]:
    norm = name.replace("-", "_")
    dist = f"{norm}-{version}.dist-info"
    files = {**{k: v.encode() for k, v in modules.items()},
             f"{dist}/METADATA": (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                  f"License-Expression: MIT\n{requires}").encode(),
             f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: selfmcp-tests\n"
                              b"Root-Is-Purelib: true\nTag: py3-none-any\n"}
    if scripts:
        files[f"{dist}/entry_points.txt"] = f"[console_scripts]\n{scripts}\n".encode()
    def digest(d: bytes) -> str:
        return base64.urlsafe_b64encode(hashlib.sha256(d).digest()).rstrip(b"=").decode()

    record = [f"{p},sha256={digest(d)},{len(d)}" for p, d in files.items()]
    files[f"{dist}/RECORD"] = ("\n".join([*record, f"{dist}/RECORD,,"]) + "\n").encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p, d in files.items():
            z.writestr(p, d)
    return f"{norm}-{version}-py3-none-any.whl", buf.getvalue()


def synthetic_cache(cache: Path, version: str) -> dict[str, Any]:
    """A vendor cache as ``fetch`` leaves it, plus the locks the curated entries carry."""
    (cache / "npm").mkdir(parents=True)
    (cache / "pypi").mkdir()
    dep = npm_pkg("selfmcp-vendor-dep", version,
                  {"index.js": "exports.tools = ['hello', 'world'];\n"})
    root = npm_pkg("selfmcp-vendor-root", version, {"server.js": NODE_SERVER},
                   bin={"selfmcp-vendor-root": "server.js"},
                   dependencies={"selfmcp-vendor-dep": version},
                   scripts={"postinstall": "touch /tmp/should-not-run"})
    lock: dict[str, Any] = {"name": "selfmcp-catalog-lock", "lockfileVersion": 3,
                            "requires": True, "packages": {"": {
                                "name": "selfmcp-catalog-lock",
                                "dependencies": {"selfmcp-vendor-root": version}}}}
    for name, data in (("selfmcp-vendor-dep", dep), ("selfmcp-vendor-root", root)):
        (cache / "npm" / V.npm_file(name, version)).write_bytes(data)
        entry: dict[str, Any] = {
            "version": version, "license": "MIT",
            "resolved": f"https://registry.npmjs.org/{name}/-/{name}-{version}.tgz",
            "integrity": "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()}
        if name == "selfmcp-vendor-root":
            entry.update(dependencies={"selfmcp-vendor-dep": version},
                         bin={"selfmcp-vendor-root": "server.js"}, hasInstallScript=True)
        lock["packages"][f"node_modules/{name}"] = entry
    pkg_json = json.dumps({"name": "selfmcp-catalog-lock", "private": True,
                           "dependencies": {"selfmcp-vendor-root": version}}, indent=2) + "\n"
    npm_files = {"package.json": pkg_json, "package-lock.json": json.dumps(lock, indent=2)}

    dep_whl = py_wheel("selfmcp-vendor-dep", version,
                       {"selfmcp_vendor_dep/__init__.py": "TOOLS = ['hello', 'world']\n"})
    root_whl = py_wheel("selfmcp-vendor-root", version,
                        {"selfmcp_vendor_root/__init__.py": PY_SERVER},
                        requires=f"Requires-Dist: selfmcp-vendor-dep=={version}\n",
                        scripts="selfmcp-vendor-root = selfmcp_vendor_root:main")
    req = ""
    for (fname, data), name in ((dep_whl, "selfmcp-vendor-dep"),
                                (root_whl, "selfmcp-vendor-root")):
        (cache / "pypi" / fname).write_bytes(data)
        req += f"{name}=={version} \\\n    --hash=sha256:{hashlib.sha256(data).hexdigest()}\n"
    index = {"entries": {
        "vnpm": {"ecosystem": "npm", "package": "selfmcp-vendor-root", "version": version,
                 "files": sorted(p.name for p in (cache / "npm").iterdir()),
                 "bin": {"selfmcp-vendor-root": "server.js"}},
        "vpy": {"ecosystem": "pypi", "package": "selfmcp-vendor-root", "version": version,
                "files": sorted(p.name for p in (cache / "pypi").iterdir()),
                "scripts": ["selfmcp-vendor-root"]}}}
    (cache / "index.json").write_text(json.dumps(index))
    return {"npm": npm_files, "pypi": {"requirements.txt": req}, "index": index}


async def test_vendored_pipeline(engine: Orchestrator, rig: Rig, tmp_path: Path):
    version = f"1.0.{secrets.randbelow(10**6)}"
    made = synthetic_cache(tmp_path / "cache", version)
    res = V.publish(tmp_path / "cache")
    assert res["published"] == 4, res
    assert V.publish(tmp_path / "cache") == {"published": 0, "present": 4}  # idempotent
    for cid, eco in (("vnpm", "npm"), ("vpy", "pypi")):
        manifest = {"schema": "selfmcp.connector/v1", "id": cid, "transport": "stdio",
                    "source": {"kind": eco, "identifier": "selfmcp-vendor-root",
                               "version": version},
                    "run": {"mode": "on_demand", "limits": {"memory_mb": LIMIT_MB}}}
        names = await install_and_list(engine, rig, manifest, made[eco],
                                       made["index"]["entries"][cid])
        assert names == ["hello", "world"], cid


# ------------------------------------------------------------------ the curated entries

def _curated_ids() -> list[str]:
    return [e.id for e in V.entries()]


@pytest.mark.parametrize("cid", _curated_ids())
async def test_curated_package_installs_and_lists_its_tools(cid: str, engine: Orchestrator,
                                                            rig: Rig):
    entry = next(e for e in V.entries() if e.id == cid)
    if not entry.resolved:
        pytest.skip(f"{cid}: lock not resolved (owner-run `curated resolve`, ADR 0052)")
    vendored = V.status().get("entries", {}).get(cid)
    if vendored is None:
        pytest.skip(f"{cid}: not vendored (owner-run `vendor_real.py fetch`, ADR 0057)")
    V.publish()
    manifest = yaml.safe_load((V.CATALOG / f"{cid}.yaml").read_text())
    record = yaml.safe_load((V.CATALOG / f"{cid}.catalog.yaml").read_text())
    # the lockfiles the production runner sends for a catalog-origin connector
    files = curated_lock_files()({**manifest, "_review": {"origin": "catalog"}})
    assert files == entry.files
    names = await install_and_list(engine, rig, manifest, files, vendored)
    # what the pinned artifact really lists, for the owner's review (git-ignored cache)
    (V.CACHE / f"tools-{cid}.json").write_text(json.dumps(names, indent=1) + "\n")
    assert names == sorted(t["name"] for t in record["tools"]), names
