"""Install -> run -> tools callable for npm (verdaccio), pypi (pypiserver), oci (local
registry) and git (local bare repo), all through the egress proxy with no DNS in the install
container. Needs `docker compose -f deploy/compose.test.yaml --profile registries up -d`."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pytest

from selfmcp_orchestrator.models import InstallSpec

from .conftest import FIXTURE, OCI_REGISTRY, Bed, call, registries_up, sh, wait_socket

pytestmark = [pytest.mark.m2a, pytest.mark.runners, pytest.mark.registries]
HERE = Path(__file__).parent
PROBE = (FIXTURE / "probe_server.py").read_text()


@pytest.fixture(autouse=True)
def _need_registries() -> None:
    if not registries_up():
        pytest.skip("registries profile is not running")


async def _install(o, spec: InstallSpec):
    r = await o.install(spec)
    res = await o.wait_install(r.id, 300)
    assert res.state == "done", (res.error, res.log[-2000:])
    return res


def _artifact_file(bed: Bed, key: str, path: str) -> bool:
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{bed.prefix}-art-{key}:/app:ro",
                        "--entrypoint", "test", "selfmcp-runner-python:dev", "-e", path],
                       capture_output=True)
    return r.returncode == 0


# ------------------------------------------------------------------ npm
def publish_npm(version: str) -> str:
    d = Path(tempfile.mkdtemp(prefix="selfmcp-npm-"))
    try:
        shutil.copytree(HERE / "fixture_npm", d, dirs_exist_ok=True)
        pkg = json.loads((d / "package.json").read_text())
        pkg["version"] = version
        (d / "package.json").write_text(json.dumps(pkg))
        # verdaccio here accepts anonymous publish; npm still wants some token configured
        (d / ".npmrc").write_text("//127.0.0.1:4873/:_authToken=test-only\n")
        subprocess.run(["npm", "publish", "--tag", "test", "--registry",
                        "http://127.0.0.1:4873/"], cwd=d,
                       check=True, capture_output=True)
        return str(pkg["name"])
    finally:
        shutil.rmtree(d, ignore_errors=True)


async def test_npm_install_scripts_refused_unless_approved(bed: Bed, orch):
    if shutil.which("npm") is None:
        pytest.skip("npm not installed on the test host")
    o, _ = orch
    version = f"1.0.{secrets.randbelow(10**6)}"
    name = publish_npm(version)
    base = {"kind": "npm", "connector": "probenpm", "identifier": name, "version": version,
            "registry_url": "http://verdaccio:4873/", "hosts": ("verdaccio:4873",)}
    plain = await _install(o, InstallSpec(**base))
    assert plain.pin.startswith(f"npm:{name}@{version}+lock:") and plain.lock_sha256
    marker = f"/app/pkg/node_modules/{name}/POSTINSTALL_RAN"
    assert not _artifact_file(bed, plain.artifact, marker)
    approved = await _install(o, InstallSpec(**base, allow_scripts=True))
    assert _artifact_file(bed, approved.artifact, marker)
    st = await o.ensure(bed.spec("npm1", runtime="node", artifact=plain.artifact,
                                 command=["node", f"/app/pkg/node_modules/{name}/server.js"]))
    await wait_socket(bed, "npm1", st.app_token)
    assert call(bed, "npm1", st.app_token, "echo", text="from npm") == "from npm"
    assert call(bed, "npm1", st.app_token, "postinstall_ran") is False


# ------------------------------------------------------------------ pypi
def build_wheel(version: str) -> tuple[str, bytes]:
    name, mod = "selfmcp-probe-pypi", "selfmcp_probe_pypi"
    dist = f"{mod}-{version}.dist-info"
    files = {f"{mod}/__init__.py": b"", f"{mod}/__main__.py": PROBE.encode(),
             f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                 .encode(),
             f"{dist}/WHEEL": b"Wheel-Version: 1.0\nGenerator: selfmcp-tests\n"
                              b"Root-Is-Purelib: true\nTag: py3-none-any\n"}
    record = []
    for path, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(data)}")
    record.append(f"{dist}/RECORD,,")
    files[f"{dist}/RECORD"] = ("\n".join(record) + "\n").encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for path, data in files.items():
            z.writestr(path, data)
    return f"{mod}-{version}-py3-none-any.whl", buf.getvalue()


async def test_pypi_install_and_run(bed: Bed, orch):
    o, _ = orch
    version = f"1.0.{secrets.randbelow(10**6)}"
    fname, wheel = build_wheel(version)
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / fname).write_bytes(wheel)
        sh("curl", "-fsS", "--form-string", ":action=file_upload",
           "-F", f"content=@{Path(d) / fname}", "http://127.0.0.1:18080/")
    res = await _install(o, InstallSpec(kind="pypi", connector="probepy",
                                        identifier="selfmcp-probe-pypi", version=version,
                                        index_url="http://pypiserver:8080/simple/",
                                        hosts=("pypiserver:8080",)))
    assert res.pin.startswith(f"pypi:selfmcp-probe-pypi=={version}+lock:")
    assert f"selfmcp-probe-pypi=={version}" in (res.lock_text or "")
    st = await o.ensure(bed.spec("py1", artifact=res.artifact,
                                 command=["python", "-m", "selfmcp_probe_pypi"]))
    await wait_socket(bed, "py1", st.app_token)
    assert call(bed, "py1", st.app_token, "echo", text="from pypi") == "from pypi"


# ------------------------------------------------------------------ oci
async def test_oci_from_local_registry_pinned_by_digest(bed: Bed, orch):
    o, _ = orch
    tag = f"{OCI_REGISTRY}/selfmcp-test/probe:{secrets.token_hex(4)}"
    ctx = io.BytesIO()
    with tarfile.open(fileobj=ctx, mode="w") as tar:
        for name, data in {"Dockerfile": b"FROM selfmcp-runner-python:dev\n"
                                         b"COPY probe_server.py /opt/probe/probe_server.py\n",
                           "probe_server.py": PROBE.encode()}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    sh("docker", "build", "-q", "-t", tag, "-", input=ctx.getvalue())
    sh("docker", "push", "-q", tag)
    sh("docker", "image", "rm", tag)
    res = await _install(o, InstallSpec(kind="oci", connector="probeoci", image=tag))
    assert res.image and res.image.startswith(f"{OCI_REGISTRY}/selfmcp-test/probe@sha256:")
    st = await o.ensure(bed.spec("oci1", runtime="oci", artifact=None, image=res.image,
                                 command=["python", "/opt/probe/probe_server.py"]))
    try:
        await wait_socket(bed, "oci1", st.app_token)
        assert call(bed, "oci1", st.app_token, "echo", text="from oci") == "from oci"
    finally:
        await o.stop("oci1")
        sh("docker", "image", "rm", res.image, check=False)


# ------------------------------------------------------------------ git
GIT_SCRIPT = r"""
set -e
mkdir -p /w && cd /w
printf '%s' "$PROBE" | base64 -d > probe_server.py
git init -q -b main . && git -c user.name=t -c user.email=t@example.com add .
git -c user.name=t -c user.email=t@example.com commit -qm fixture
rm -rf "/srv/git/$REPO" && git clone -q --bare /w "/srv/git/$REPO"
cd "/srv/git/$REPO" && git update-server-info && git rev-parse HEAD
"""


async def test_git_install_pinned_by_commit(bed: Bed, orch):
    o, _ = orch
    repo = f"probe-{secrets.token_hex(3)}.git"
    vol = "selfmcp-registries-git:/srv/git"
    sha = sh("docker", "run", "--rm", "--user", "0:0", "-v", vol,
             "-e", f"PROBE={base64.b64encode(PROBE.encode()).decode()}", "-e", f"REPO={repo}",
             "--entrypoint", "sh", "selfmcp-runner-python:dev", "-c", GIT_SCRIPT).strip()
    assert len(sha) == 40
    res = await _install(o, InstallSpec(kind="git", connector="probegit",
                                        url=f"http://gitsrv:8000/{repo}", commit=sha,
                                        build="python", hosts=("gitsrv:8000",)))
    assert res.pin.startswith(f"git:{sha}+lock:")
    st = await o.ensure(bed.spec("git1", artifact=res.artifact,
                                 command=["python", "/app/src/probe_server.py"]))
    await wait_socket(bed, "git1", st.app_token)
    assert call(bed, "git1", st.app_token, "echo", text="from git") == "from git"
    bad = await o.install(InstallSpec(kind="git", connector="probegit",
                                      url=f"http://gitsrv:8000/{repo}", commit="0" * 40,
                                      build="python", hosts=("gitsrv:8000",)))
    assert (await o.wait_install(bad.id, 120)).state == "error"
