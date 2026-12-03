"""Dockerfile build end to end with rootless BuildKit (ADR 0057): fetch-only shows the
Dockerfile, an approved build pulls its runner base from the local OCI registry through the
egress proxy, loads the image, pins it by id, and the image runs behind the bridge. Needs
`docker compose -f deploy/compose.test.yaml --profile registries up -d` and the BuildKit
image (pulled once)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import subprocess
import tarfile
from dataclasses import replace

import pytest

from selfmcp_orchestrator.docker import Docker
from selfmcp_orchestrator.engine import Orchestrator
from selfmcp_orchestrator.models import InstallSpec, RunSpec

from .conftest import OCI_INNER, OCI_PUSH, ROOT, Rig, call_tool, registries_up, sh

pytestmark = [pytest.mark.m4, pytest.mark.scaffold, pytest.mark.runners,
              pytest.mark.registries]
PROBE = (ROOT / "tests/integration/runners/fixture_connector/probe_server.py").read_bytes()


def tgz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), mtime=0)


@pytest.fixture(scope="module")
def build_rig(rig: Rig):
    if not registries_up():
        pytest.skip("registries profile is not running")
    have = subprocess.run(["docker", "image", "inspect", rig.settings.buildkit_image],
                          capture_output=True)
    if have.returncode != 0:
        r = subprocess.run(["docker", "pull", "-q", rig.settings.buildkit_image],
                           capture_output=True)
        if r.returncode != 0:
            pytest.skip("BuildKit image not available (pull it once)")
    tag = rig.prefix.removeprefix("selfmcp-")
    runner = f"selfmcp-runner-python:{tag}"  # this tree's bridge (fetch-only dockerfile)
    sh("docker", "build", "-q", "--label", f"selfmcp.test={rig.prefix}", "-f",
       str(ROOT / "deploy/images/runner-python.Dockerfile"), "-t", runner, str(ROOT))
    base = f"{OCI_PUSH}/selfmcp-test/runner-base:{tag}"
    sh("docker", "tag", runner, base)
    sh("docker", "push", "-q", base)
    return replace(rig.settings, runner_python_image=runner), f"{OCI_INNER}/selfmcp-test/" \
        f"runner-base:{tag}"


async def test_fetch_approve_build_run(build_rig, rig: Rig):
    settings, base = build_rig
    o = Orchestrator(settings, Docker(settings.docker_socket))
    await o.startup(ticker=False)
    try:
        dockerfile = (f"FROM {base}\nCOPY probe_server.py /opt/probe/probe_server.py\n"
                      "LABEL org.example.built=yes\n").encode()
        src = tgz({"Dockerfile": dockerfile, "probe_server.py": PROBE})
        common = {"kind": "local", "connector": "built", "build": "dockerfile",
                  "trust": "user", "source_b64": base64.b64encode(src).decode(),
                  "source_sha256": hashlib.sha256(src).hexdigest()}
        r = await o.install(InstallSpec.model_validate(common))
        res = await o.wait_install(r.id, 300)
        assert res.state == "done", (res.error, res.log)
        assert res.lock_text == dockerfile.decode() and res.image is None
        df_sha = hashlib.sha256(dockerfile).hexdigest()
        assert res.lock_sha256 == df_sha
        await o.drop_artifact(res.artifact)

        r = await o.install(InstallSpec.model_validate({
            **common, "build_approval": "ap_test", "dockerfile_sha256": df_sha,
            "build_hosts": [OCI_INNER]}))
        res = await o.wait_install(r.id, 600)
        assert res.state == "done", (res.error, res.log[-3000:])
        assert res.image and res.image.startswith("sha256:") and res.artifact is None
        assert res.pin.endswith("+image:" + res.image)
        info = await o.docker.image_inspect(res.image)
        assert info["Config"]["Labels"]["org.example.built"] == "yes"
        sh("docker", "image", "tag", res.image, f"selfmcp-build/built:{rig.prefix}")

        st = await o.ensure(RunSpec(instance="built1", connector="built", runtime="oci",
                                    image=res.image,
                                    command=["python", "/opt/probe/probe_server.py"],
                                    limits={"memory_mb": 64, "cpus": 0.5, "pids": 64}))
        try:
            assert await call_tool(rig, "built1", st.app_token, "echo",
                                   text="from a build") == "from a build"
        finally:
            await o.stop("built1")
    finally:
        await o.shutdown()


async def test_build_without_registry_host_fails_closed(build_rig, rig: Rig):
    settings, base = build_rig
    o = Orchestrator(settings, Docker(settings.docker_socket))
    await o.startup(ticker=False)
    try:
        dockerfile = f"FROM {base}\n".encode()
        src = tgz({"Dockerfile": dockerfile})
        spec = InstallSpec.model_validate({
            "kind": "local", "connector": "built", "build": "dockerfile", "trust": "user",
            "source_b64": base64.b64encode(src).decode(),
            "source_sha256": hashlib.sha256(src).hexdigest(), "build_approval": "ap_x",
            "dockerfile_sha256": hashlib.sha256(dockerfile).hexdigest()})
        res = await o.wait_install((await o.install(spec)).id, 300)
        assert res.state == "error" and "build failed" in (res.error or "")
    finally:
        await o.shutdown()
