"""App side of Dockerfile builds (ADR 0057): preview first (the owner reads the Dockerfile),
``connector.build`` approval bound to connector + context + Dockerfile digests, never for
``ai`` sources, approved third-party registries passed to the orchestrator."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.scaffold import BuildRequest, ScaffoldRefused
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator
from selfmcp_orchestrator.models import InstallResult
from selfmcp_server.connectors.scaffold import (
    MemoryScaffoldStore,
    OrchestratorImageBuilder,
    RegistryAllow,
    oci_install_extras,
)
from selfmcp_server.connectors.scaffold.builder import build_target

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]
DOCKERFILE = "FROM ghcr.io/example/selfmcp-runner-python@sha256:" + "a" * 64 + "\n"
CTX = "c" * 64


class Api:
    def __init__(self) -> None:
        self.specs: list[Any] = []
        self.dropped: list[str] = []

    async def install(self, spec: Any) -> InstallResult:
        self.specs.append(spec)
        if spec.build_approval is None:
            return InstallResult(id="i_1", state="done", connector=spec.connector,
                                 kind=spec.kind, artifact="art1", lock_name="Dockerfile",
                                 lock_text=DOCKERFILE, pin=f"local:{CTX}",
                                 lock_sha256=hashlib.sha256(DOCKERFILE.encode()).hexdigest())
        return InstallResult(id="i_2", state="running", connector=spec.connector,
                             kind=spec.kind)

    async def install_status(self, iid: str, wait_s: float = 0) -> InstallResult:
        return InstallResult(id=iid, state="done", connector="tool", kind="local",
                             image="sha256:" + "b" * 64, pin=f"local:{CTX}+image:x",
                             log="built")

    async def drop_artifact(self, key: str) -> None:
        self.dropped.append(key)


@pytest.fixture
def bed():
    clock = FrozenClock()
    approvals = FakeApprovals(clock=clock)
    key = approvals.add_passkey(FakeAuthenticator())
    trust = {"tool": "user", "aitool": "ai"}
    store = MemoryScaffoldStore()
    registries = RegistryAllow(store, approvals=approvals, clock=clock, allow_unverified=True)

    async def source_of(cid: str) -> tuple[dict[str, Any], str]:
        return ({"kind": "local", "connector": cid, "source_b64": "eA==",
                 "source_sha256": CTX}, trust[cid])

    api = Api()
    builder = OrchestratorImageBuilder(api, source_of=source_of, approvals=approvals,
                                       registries=registries)
    return api, builder, approvals, key, registries


async def test_preview_then_approved_build(bed):
    api, builder, approvals, key, registries = bed
    await registries.allow("registry.example.org")
    p = await builder.preview("tool")
    assert p.dockerfile == DOCKERFILE and api.dropped == ["art1"]
    assert p.approval_target == build_target("tool", CTX, p.dockerfile_sha256)
    first = api.specs[0]
    assert first.build == "dockerfile" and first.build_approval is None
    assert first.approved_registries == ("registry.example.org",)
    req = BuildRequest(connector_id="tool", context_sha256=CTX)
    with pytest.raises(ScaffoldRefused, match="approval_required"):
        await builder.build(req, approval=None)
    wrong = await approvals.approve("connector.build", "tool:other", key)
    with pytest.raises(ScaffoldRefused, match="approval_invalid"):
        await builder.build(req, approval=wrong)
    tok = await approvals.approve("connector.build", p.approval_target, key)
    res = await builder.build(req, approval=tok)
    assert res.image_digest == "sha256:" + "b" * 64
    built = api.specs[-1]
    assert built.dockerfile_sha256 == p.dockerfile_sha256 and built.build_approval
    with pytest.raises(ScaffoldRefused, match="approval_invalid"):  # single use
        await builder.build(req, approval=tok)


async def test_build_needs_a_preview_and_never_for_ai(bed):
    api, builder, approvals, key, _ = bed
    tok = await approvals.approve("connector.build", build_target("tool", CTX, "d" * 64), key)
    with pytest.raises(ScaffoldRefused, match="preview_required"):
        await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX),
                            approval=tok)
    with pytest.raises(ScaffoldRefused, match="no_builds_for_ai"):
        await builder.preview("aitool")
    assert api.specs == []


async def test_oci_extras_only_for_approved_hosts(bed):
    *_, registries = bed
    assert await oci_install_extras(registries, {"kind": "oci",
                                                 "image": "quay.example.net/a/b:1"}) == {}
    await registries.allow("quay.example.net")
    assert await oci_install_extras(registries, {"kind": "oci",
                                                 "image": "quay.example.net/a/b:1"}) == {
        "approved_registries": ["quay.example.net"]}
    assert await oci_install_extras(registries, {"kind": "npm"}) == {}
    assert await oci_install_extras(None, {"kind": "oci", "image": "x/y"}) == {}


async def test_dev_profile_builds_without_a_factor(bed):
    api, builder, *_ = bed
    builder.allow_unverified = True
    p = await builder.preview("tool")
    res = await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX),
                              approval=None)
    assert res.image_digest.startswith("sha256:")
    assert api.specs[-1].build_approval == "dev-unverified"
    assert api.specs[-1].dockerfile_sha256 == p.dockerfile_sha256


def _builder(api: Api, approvals: Any, ctx: dict[str, str], index: Any = None
             ) -> OrchestratorImageBuilder:
    async def source_of(cid: str) -> tuple[dict[str, Any], str]:
        return ({"kind": "local", "connector": cid, "source_b64": "eA==",
                 "source_sha256": ctx["sha"]}, "user")

    return OrchestratorImageBuilder(api, source_of=source_of, approvals=approvals,
                                    index=index)


async def test_build_refuses_a_source_changed_since_the_preview(bed):
    api, _, approvals, key, _ = bed
    ctx = {"sha": CTX}
    builder = _builder(api, approvals, ctx)
    p = await builder.preview("tool")
    tok = await approvals.approve("connector.build", p.approval_target, key)
    ctx["sha"] = "e" * 64
    with pytest.raises(ScaffoldRefused, match="context_changed"):
        await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX),
                            approval=tok)
    assert all(s.build_approval is None for s in api.specs)  # nothing was built
    ctx["sha"] = CTX  # the token was not spent on the refused build
    assert (await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX),
                                approval=tok)).image_digest


async def test_build_options_are_bound_by_the_approval(bed):
    api, _, approvals, key, _ = bed
    builder = _builder(api, approvals, {"sha": CTX})
    plain = await builder.preview("tool")
    tok = await approvals.approve("connector.build", plain.approval_target, key)
    with pytest.raises(ScaffoldRefused, match="preview_required"):
        await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX,
                                         build_args={"FLAVOUR": "evil"}), approval=tok)
    with_args = await builder.preview("tool", build_args={"FLAVOUR": "x"})
    assert with_args.approval_target != plain.approval_target
    with pytest.raises(ScaffoldRefused, match="approval_invalid"):
        await builder.build(BuildRequest(connector_id="tool", context_sha256=CTX,
                                         build_args={"FLAVOUR": "x"}), approval=tok)


async def test_built_image_is_pinned_and_picked_up_by_the_install(bed, tmp_path):
    from selfmcp_server.connectors.runner import (
        ArtifactIndex,
        LocalSources,
        RunnerError,
        RunnerOrchestrator,
    )

    api, _, approvals, key, _ = bed
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "tool").mkdir()
    (tmp_path / "src" / "tool" / "Dockerfile").write_text(DOCKERFILE)
    sources = LocalSources(tmp_path / "src")
    index = ArtifactIndex(tmp_path / "artifacts.json")
    manifest = {"id": "tool", "source": {"kind": "local", "path": "tool",
                                         "build": "dockerfile"},
                "entrypoint": {"command": "python", "args": ["-m", "tool"]}}
    from selfmcp_server.connectors.runner import install_spec

    fetch = install_spec(manifest, sources)
    assert fetch["build"] == "dockerfile" and "build_approval" not in fetch
    ctx = {"sha": fetch["source_sha256"]}
    builder = _builder(api, approvals, ctx, index=index)
    runner = RunnerOrchestrator(api, None, records=None, index=index,  # type: ignore[arg-type]
                                sources=sources)
    with pytest.raises(RunnerError, match="connector build tool"):
        await runner.install("u_tool", manifest)
    p = await builder.preview("tool")
    tok = await approvals.approve("connector.build", p.approval_target, key)
    res = await builder.build(BuildRequest(connector_id="tool", context_sha256=ctx["sha"]),
                              approval=tok)
    pin = await runner.install("u_tool", manifest)
    assert pin == f"local:{CTX}+image:x"
    assert index.get(pin)["image"] == res.image_digest

    from selfmcp_orchestrator.mapping import run_spec

    spec = run_spec(manifest, instance="u_tool", artifact=None, image=res.image_digest)
    assert spec.runtime == "oci" and spec.image == res.image_digest


class InstallApi:
    def __init__(self) -> None:
        self.specs: list[Any] = []

    async def install(self, spec: Any) -> InstallResult:
        self.specs.append(spec)
        return InstallResult(id="i_9", state="done", connector=spec.connector,
                             kind=spec.kind, artifact="ab" * 12, pin="p:1",
                             image=spec.image, launcher="mcp-server-x")


async def test_runner_sends_approved_registries_and_curated_locks(bed, tmp_path):
    from selfmcp_server.connectors.runner import ArtifactIndex, LocalSources, RunnerOrchestrator

    *_, registries = bed
    api = InstallApi()
    index = ArtifactIndex(tmp_path / "a.json")
    runner = RunnerOrchestrator(api, None, records=None, index=index,  # type: ignore[arg-type]
                                sources=LocalSources(None))
    runner.approved_registries = registries.approved
    oci = {"id": "pulled", "source": {"kind": "oci", "image": "quay.example.net/a/b",
                                      "digest": "sha256:" + "c" * 64}}
    await runner.install("u_p", oci)
    assert api.specs[-1].approved_registries == ()
    await registries.allow("quay.example.net")
    await runner.install("u_p", oci)
    assert api.specs[-1].approved_registries == ("quay.example.net",)

    npm = {"id": "memory", "source": {"kind": "npm", "identifier": "@example/m",
                                      "version": "1.0.0"}}
    calls: list[Any] = []
    runner.lock_files = lambda m: calls.append(m) or {"package-lock.json": "{}"}
    await runner.install("u_m", npm)
    assert api.specs[-1].files == {"package-lock.json": "{}"} and calls == [npm]
    assert index.get("p:1")["launcher"] == "mcp-server-x"


def test_curated_lock_files_only_for_catalog_origin():
    from selfmcp_server.catalog.curated import FileCuratedCatalog
    from selfmcp_server.connectors.module import curated_lock_files

    files = curated_lock_files()
    cat = FileCuratedCatalog()
    cid = cat.ids()[0]
    assert files({"id": cid, "_review": {"origin": "upload"}}) == {}
    assert files({"id": cid, "_review": {"origin": "catalog"}}) == cat.install_files(cid)
    assert files({"id": "not-there", "_review": {"origin": "catalog"}}) == {}
