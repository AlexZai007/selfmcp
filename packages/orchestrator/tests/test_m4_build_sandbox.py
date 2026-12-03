"""M4 build path, scaffold sandbox and third-party registries on FakeDocker (ADR 0057)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import tarfile

import pytest
from pydantic import ValidationError

from selfmcp_orchestrator import build as BLD
from selfmcp_orchestrator.engine import BadRequest
from selfmcp_orchestrator.models import InstallSpec, RunSpec, SandboxSpec
from selfmcp_orchestrator.testing import FakeClock, FakeDocker, fake_orchestrator, fake_settings

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]

SHA = "a" * 64
DOCKERFILE = "FROM ghcr.io/example/runner-python@sha256:" + "b" * 64 + "\n"
DF_SHA = hashlib.sha256(DOCKERFILE.encode()).hexdigest()


def tgz(files: dict[str, bytes], *, extra: list[tarfile.TarInfo] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tar.addfile(info)
    return gzip.compress(buf.getvalue())


def sandbox_spec(data: bytes, **kw) -> SandboxSpec:
    return SandboxSpec(language=kw.pop("language", "python"),
                       source_b64=base64.b64encode(data).decode(),
                       source_sha256=hashlib.sha256(data).hexdigest(), **kw)


def build_spec(**kw) -> InstallSpec:
    base = {"kind": "local", "connector": "built", "build": "dockerfile", "trust": "user",
            "source_b64": base64.b64encode(b"x").decode(), "source_sha256": SHA}
    base.update(kw)
    return InstallSpec.model_validate(base)


def dockerfile_install(spec: dict) -> tuple[int, dict]:
    return 0, {"ok": True, "pin": f"local:{SHA}+lock:{DF_SHA}", "lock_name": "Dockerfile",
               "lock_sha256": DF_SHA, "lock_text": DOCKERFILE}


# ------------------------------------------------------------------ models
def test_dockerfile_builds_never_for_ai_and_need_known_trust():
    with pytest.raises(ValidationError, match="ai sources"):
        build_spec(trust="ai")
    with pytest.raises(ValidationError, match="known trust"):
        build_spec(trust=None)
    with pytest.raises(ValidationError, match="never allowed for ai"):
        InstallSpec(kind="npm", connector="x", identifier="p", version="1", trust="ai",
                    allow_scripts=True)
    with pytest.raises(ValidationError, match="git or local"):
        InstallSpec(kind="npm", connector="x", identifier="p", version="1", build="dockerfile",
                    trust="user")


@pytest.mark.parametrize("bad", [
    {"dockerfile": "../Dockerfile"}, {"dockerfile": "/etc/passwd"}, {"dockerfile": "a/../../b"},
    {"build_target": "-x"}, {"build_args": {"A B": "1"}}, {"build_args": {"A": "x\ny"}},
    {"build_approval": "ap_1"},  # approved build without the approved Dockerfile hash
])
def test_build_options_validated(bad):
    with pytest.raises(ValidationError):
        build_spec(**bad)


def test_build_options_need_build_dockerfile():
    with pytest.raises(ValidationError, match="build=dockerfile"):
        InstallSpec(kind="local", connector="x", build="python", source_b64="eA==",
                    source_sha256=SHA, build_args={"A": "1"})


def test_sandbox_caps():
    with pytest.raises(ValidationError):
        sandbox_spec(b"x", timeout_s=121)
    with pytest.raises(ValidationError):
        sandbox_spec(b"x", memory_mb=512)


def test_run_spec_accepts_a_local_image_id_only_as_full_id():
    RunSpec(instance="b", connector="b", runtime="oci", image="sha256:" + "c" * 64,
            command=["x"])
    with pytest.raises(ValidationError):
        RunSpec(instance="b", connector="b", runtime="oci", image="sha256:abc", command=["x"])


# ------------------------------------------------------------------ bodies
def test_build_body_is_rootless_and_bounded():
    s = fake_settings()
    body = BLD.build_body(s, build_spec(build_args={"VER": "1"}, build_target="run"),
                          artifact="ab" * 12, out_volume="o", network="none", proxy_ip=None,
                          build_id="1", image_name="selfmcp-build/built:1")
    hc = body["HostConfig"]
    assert body["User"] == "1000:1000" and hc["CapDrop"] == ["ALL"]
    assert hc["CapAdd"] == ["SETUID", "SETGID"] and "Privileged" not in hc
    assert hc["Memory"] == s.build_memory_mb * 1024 * 1024
    ctx = next(m for m in hc["Mounts"] if m["Target"] == "/ctx")
    assert ctx["ReadOnly"] is True
    assert "--opt" in body["Cmd"] and "build-arg:VER=1" in body["Cmd"]
    assert "target=run" in body["Cmd"]
    assert not any("HTTP_PROXY" in e for e in body["Env"])


def test_sandbox_body_has_no_network_and_fixed_command():
    s = fake_settings()
    body = BLD.sandbox_body(s, sandbox_spec(b"x", language="node"), "r1")
    hc = body["HostConfig"]
    assert hc["NetworkMode"] == "none" and body["NetworkDisabled"] is True
    assert hc["Memory"] == 256 * 1024 * 1024 and hc["CapDrop"] == ["ALL"]
    assert body["User"] == "10001:10001" and body["Entrypoint"] == ["node", "--test"]
    assert body["Image"] == s.scaffold_node_image
    py = BLD.sandbox_body(s, sandbox_spec(b"x"), "r2")
    assert py["Entrypoint"][:3] == ["python3", "-m", "pytest"]


def test_sanitize_project_refuses_links_and_escapes():
    ok = BLD.sanitize_project(tgz({"tests/test_a.py": b"x", "src/m.py": b"y"}))
    with tarfile.open(fileobj=io.BytesIO(ok)) as t:
        names = {m.name: m.uid for m in t.getmembers()}
    assert names == {"opt/scaffold/w/tests/test_a.py": 10001, "opt/scaffold/w/src/m.py": 10001}
    link = tarfile.TarInfo("evil")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    with pytest.raises(ValueError, match="regular files"):
        BLD.sanitize_project(tgz({}, extra=[link]))
    with pytest.raises(ValueError, match="bad path"):
        BLD.sanitize_project(tgz({"../x": b"1"}))


# ------------------------------------------------------------------ engine
async def test_sandbox_statuses():
    d = FakeDocker()
    o = await fake_orchestrator(fake_settings(), d, FakeClock())
    data = tgz({"tests/test_a.py": b"def test(): pass\n"})
    r = await o.sandbox(sandbox_spec(data))
    assert r.status == "passed" and "1 passed" in r.log
    created = [c for c in d.calls if c[0] == "create" and "-sbx-" in c[1]]
    assert created
    d.sandbox_result = (1, b"1 failed\n")
    assert (await o.sandbox(sandbox_spec(data))).status == "failed"
    d.sandbox_result = (124, b"")
    assert (await o.sandbox(sandbox_spec(data))).status == "timeout"
    bad = sandbox_spec(data)
    bad = bad.model_copy(update={"source_sha256": SHA})
    assert (await o.sandbox(bad)).status == "error"


async def test_dockerfile_fetch_only_without_approval():
    d = FakeDocker(install_result=dockerfile_install)
    o = await fake_orchestrator(fake_settings(), d, FakeClock())
    r = await o.install(build_spec())
    res = await o.wait_install(r.id, 5)
    assert res.state == "done" and res.lock_text == DOCKERFILE and res.image is None
    assert not [c for c in d.calls if c[0] == "create" and "-build-" in c[1]]


async def test_approved_build_loads_image_and_drops_source():
    d = FakeDocker(install_result=dockerfile_install)
    o = await fake_orchestrator(fake_settings(), d, FakeClock())
    r = await o.install(build_spec(build_approval="ap_123", dockerfile_sha256=DF_SHA))
    res = await o.wait_install(r.id, 5)
    assert res.state == "done", res.error
    assert res.image and res.image.startswith("sha256:") and res.artifact is None
    assert res.pin.endswith(f"+image:{res.image}")
    assert ("archive", "/out/image.tar") in d.calls
    assert not any(v.startswith("selfmcp-art-") for v in d.volumes_)  # source dropped
    assert not any(v.startswith("selfmcp-bout-") for v in d.volumes_)
    # the loaded image runs like an OCI image (no registry check for a local id)
    st = await o.start(RunSpec(instance="b1", connector="built", runtime="oci",
                               image=res.image, command=["python", "-m", "x"]))
    assert st.state == "running"


async def test_build_refused_when_dockerfile_changed_or_not_on_runner_base():
    d = FakeDocker(install_result=dockerfile_install)
    o = await fake_orchestrator(fake_settings(), d, FakeClock())
    r = await o.install(build_spec(build_approval="ap_1", dockerfile_sha256="c" * 64))
    res = await o.wait_install(r.id, 5)
    assert res.state == "error" and "differs from the approved" in (res.error or "")
    d.build_labels = {}
    r = await o.install(build_spec(build_approval="ap_2", dockerfile_sha256=DF_SHA))
    res = await o.wait_install(r.id, 5)
    assert res.state == "error" and "runner base" in (res.error or "")
    assert any(c[0] == "rmi" for c in d.calls)
    d.build_labels = {"io.selfmcp.runner-base": "python"}
    d.build_exit = 1
    r = await o.install(build_spec(build_approval="ap_3", dockerfile_sha256=DF_SHA))
    res = await o.wait_install(r.id, 5)
    assert res.state == "error" and "build failed" in (res.error or "")


async def test_build_hosts_need_install_list_or_approved_registry():
    o = await fake_orchestrator(fake_settings(), FakeDocker(install_result=dockerfile_install),
                                FakeClock())
    with pytest.raises(BadRequest, match="build host"):
        await o.install(build_spec(build_hosts=("registry.example.org",)))
    r = await o.install(build_spec(build_hosts=("registry.example.org",),
                                   approved_registries=("registry.example.org",),
                                   build_approval="ap_t", dockerfile_sha256=DF_SHA))
    await o.wait_install(r.id, 5)
    builds = [b for n, b in o.docker.created.items() if "-build-" in n]
    assert builds, "no build container"
    env = builds[0].get("Env") or []
    assert any(e.startswith("HTTPS_PROXY=http://") for e in env)  # build hosts, not hosts


async def test_third_party_registry_needs_owner_approval():
    d = FakeDocker()
    o = await fake_orchestrator(fake_settings(), d, FakeClock())
    image = "quay.example.net/acme/tool:1.0"
    with pytest.raises(BadRequest, match=r"registry\.allow"):
        await o.install(InstallSpec(kind="oci", connector="t", image=image))
    r = await o.install(InstallSpec(kind="oci", connector="t", image=image,
                                    approved_registries=("quay.example.net",)))
    res = await o.wait_install(r.id, 5)
    assert res.state == "done" and res.image and "@sha256:" in res.image
    run = {"instance": "t1", "connector": "t", "runtime": "oci", "image": res.image,
           "command": ["python", "-m", "x"]}
    with pytest.raises(BadRequest, match="allow-list"):
        await o.start(RunSpec.model_validate(run))
    st = await o.start(RunSpec.model_validate({**run,
                                               "approved_registries": ["quay.example.net"]}))
    assert st.state == "running"


async def test_docker_hub_images_still_need_an_explicit_host():
    o = await fake_orchestrator(fake_settings(), FakeDocker(), FakeClock())
    with pytest.raises(BadRequest, match="explicit registry host"):
        await o.install(InstallSpec(kind="oci", connector="t", image="acme/tool:1",
                                    approved_registries=("docker.io",)))
