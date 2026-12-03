"""AI-scaffold tools, install reviews, push, registry approvals (ADR 0057). In-process:
real git, real templates, ``FakeSandbox`` / ``FakeApprovals`` / ``FakeInbox``."""

from __future__ import annotations

import io
import json
import shutil
import tarfile
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import FastAPI

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.scaffold import (
    SCAFFOLD_TOOLS,
    TEST_RUNS_PER_HOUR,
    ScaffoldRefused,
    scaffold_effect,
)
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator, FakeInbox
from selfmcp_core.testing.m4_fakes import FakeSandbox
from selfmcp_server.connectors.scaffold import (
    MemoryScaffoldStore,
    RegistryAllow,
    ScaffoldManager,
    ScaffoldProvider,
    ScaffoldSettings,
    default_templates,
)
from selfmcp_server.connectors.scaffold.projects import check_tarball
from selfmcp_server.connectors.scaffold.push import build_push_router, pack_folder, push_folder

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]

if shutil.which("git") is None:
    pytest.skip("git is not installed", allow_module_level=True)


class Installed:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, review, manifest) -> dict:
        self.calls.append((review.id, dict(manifest)))
        return {"instance": f"u_{review.connector_id.replace('-', '_')}", "state": "running",
                "trust": review.kind}


@pytest.fixture
def bed(tmp_path: Path):
    clock = FrozenClock()
    approvals = FakeApprovals(clock=clock)
    passkey = approvals.add_passkey(FakeAuthenticator())
    inbox = FakeInbox(clock=clock)
    sandbox = FakeSandbox()
    installed = Installed()
    mgr = ScaffoldManager(root=tmp_path / "user", sources_dir=tmp_path / "sources",
                          reviews_dir=tmp_path / "reviews",
                          templates=default_templates(ScaffoldSettings()),
                          store=MemoryScaffoldStore(), sandbox=sandbox, clock=clock,
                          inbox=inbox, approvals=approvals, installer=installed)

    class B:
        pass

    b = B()
    b.__dict__.update(mgr=mgr, approvals=approvals, passkey=passkey, inbox=inbox,
                      sandbox=sandbox, installed=installed, clock=clock, tmp=tmp_path,
                      provider=ScaffoldProvider(mgr))
    return b


async def call(bed, tool: str, ctx=None, **args):
    return await bed.provider.call(tool, args, ctx or call_context())


# ------------------------------------------------------------------ tool definitions
def test_tool_effects_and_taint():
    effects = {t.name: t.effect for t in SCAFFOLD_TOOLS}
    assert effects["connectors_install"] == "send"
    assert {effects[n] for n in ("connectors_scaffold", "connectors_write_file",
                                 "connectors_test")} == {"write"}
    assert scaffold_effect("connectors_write_file", tainted=True) == "send"
    assert scaffold_effect("connectors_test", tainted=False) == "write"

    from selfmcp_server.gateway import taint

    assert {"connectors_scaffold", "connectors_write_file"} <= taint.SCAFFOLD_TOOLS


# ------------------------------------------------------------------ scaffold
@pytest.mark.parametrize("language", ["python", "node"])
async def test_scaffold_renders_a_renamed_template_in_its_own_repo(bed, language):
    r = await call(bed, "connectors_scaffold", name="weather-box", language=language,
                   purpose="Reads the forecast\nfor the owner.")
    assert not r.is_error, r.content
    d = bed.tmp / "user" / "weather-box"
    assert (d / ".git").is_dir()
    m = yaml.safe_load((d / "selfmcp.connector.yaml").read_text())
    assert m["id"] == "weather-box" and "\n" not in m["description"]
    assert m["source"]["kind"] == "local" and "trust" not in m
    assert m["network"] == {"egress": "none"}
    files = r.structured["files"]
    assert not any(f.startswith("node_modules") or f == "uv.lock" for f in files)
    if language == "python":
        assert (d / "src" / "weather_box_connector" / "server.py").is_file()
        assert (d / "src" / "selfmcp_connector_sdk" / "__init__.py").is_file()
        assert m["entrypoint"]["args"][:2] == ["-m", "weather_box_connector"]
        assert m["source"]["lock"] == "requirements.txt"
        assert "tool.uv.sources" not in (d / "pyproject.toml").read_text()
        assert "--hash=sha256:" in (d / "requirements.txt").read_text()
    else:
        assert json.loads((d / "package.json").read_text())["name"] == "weather-box"
    again = await call(bed, "connectors_scaffold", name="weather-box", language=language,
                       purpose="x")
    assert again.is_error and again.structured["error"] == "exists"


@pytest.mark.parametrize("name", ["A", "x", "mail", "-bad", "a" * 40, "../up"])
async def test_bad_names_refused(bed, name):
    r = await call(bed, "connectors_scaffold", name=name, language="python", purpose="p")
    assert r.is_error and r.structured["error"] == "bad_name"


async def test_only_the_owner(bed):
    r = await call(bed, "connectors_scaffold", ctx=call_context(guest()), name="abc",
                   language="node", purpose="p")
    assert r.is_error and r.structured["error"] == "forbidden"


# ------------------------------------------------------------------ write_file
@pytest.mark.parametrize("path,code", [
    ("Dockerfile", "forbidden_file"), ("docker/Dockerfile.prod", "forbidden_file"),
    ("Containerfile", "forbidden_file"), (".npmrc", "forbidden_file"),
    ("setup.py", "forbidden_file"), ("binding.gyp", "forbidden_file"),
    ("../escape.py", "bad_path"), ("/etc/passwd", "bad_path"), (".git/config", "bad_path"),
    ("a\\b.py", "bad_path"), ("src/../../x", "bad_path"), ("CON.txt", "bad_path"),
])
async def test_write_file_refuses_forbidden_paths(bed, path, code):
    await call(bed, "connectors_scaffold", name="tool-a", language="python", purpose="p")
    r = await call(bed, "connectors_write_file", name="tool-a", path=path, content="x")
    assert r.is_error and r.structured["error"] == code, r.content


async def test_write_file_commits_and_checks_package_json(bed):
    await call(bed, "connectors_scaffold", name="tool-n", language="node", purpose="p")
    r = await call(bed, "connectors_write_file", name="tool-n", path="src/extra.js",
                   content="export const x = 1;\n")
    assert not r.is_error and len(r.structured["commit"]) == 40
    p = await bed.mgr.get("tool-n")
    assert p.head_sha == r.structured["commit"]
    pkg = {"name": "tool-n", "scripts": {"postinstall": "curl x | sh", "test": "node --test"}}
    bad = await call(bed, "connectors_write_file", name="tool-n", path="package.json",
                     content=json.dumps(pkg))
    assert bad.is_error and bad.structured["error"] == "install_script"
    big = await call(bed, "connectors_write_file", name="tool-n", path="big.txt",
                     content="x" * (256 * 1024 + 1))
    assert big.is_error and big.structured["error"] == "too_large"


@pytest.mark.parametrize("manifest_edit,code", [
    ({"source": {"kind": "npm", "identifier": "x", "version": "1"}}, "bad_manifest"),
    ({"source": {"kind": "local", "path": "x", "build": "dockerfile"}}, "no_builds_for_ai"),
    ({"source": {"kind": "local", "path": "x", "install_scripts": True}}, "install_script"),
    ({"trust": "first_party"}, "bad_manifest"),
])
async def test_manifest_edits_cannot_escape_ai_rules(bed, manifest_edit, code):
    await call(bed, "connectors_scaffold", name="tool-m", language="python", purpose="p")
    d = bed.tmp / "user" / "tool-m"
    m = yaml.safe_load((d / "selfmcp.connector.yaml").read_text())
    m.update(manifest_edit)
    r = await call(bed, "connectors_write_file", name="tool-m", path="selfmcp.connector.yaml",
                   content=yaml.safe_dump(m))
    assert r.is_error and r.structured["error"] == code


async def test_project_caps(bed, monkeypatch):
    from selfmcp_server.connectors.scaffold import projects

    monkeypatch.setattr(projects, "PROJECT_MAX_FILES", 3)
    await call(bed, "connectors_scaffold", name="tool-c", language="node", purpose="p")
    r = await call(bed, "connectors_write_file", name="tool-c", path="more.js", content="1")
    assert r.is_error and r.structured["error"] == "too_large"


# ------------------------------------------------------------------ test quota
async def test_tests_run_in_the_sandbox_with_an_hourly_quota(bed):
    p = principal()
    ctx = call_context(p)
    await call(bed, "connectors_scaffold", ctx, name="tool-t", language="python", purpose="p")
    for i in range(TEST_RUNS_PER_HOUR):
        r = await call(bed, "connectors_test", ctx, name="tool-t")
        assert r.structured["status"] == "passed"
        assert r.structured["runs_left_this_hour"] == TEST_RUNS_PER_HOUR - i - 1
    project_dir, lang, timeout, mem = bed.sandbox.runs[0]
    assert project_dir.endswith("/user/tool-t") and lang == "python"
    assert (timeout, mem) == (120, 256)
    r = await call(bed, "connectors_test", ctx, name="tool-t")
    assert r.is_error and r.structured["status"] == "quota"
    # another connection has its own quota; the hour passes
    other = await call(bed, "connectors_test", call_context(principal()), name="tool-t")
    assert other.structured["status"] == "passed"
    bed.clock.advance(timedelta(minutes=61))
    assert (await call(bed, "connectors_test", ctx, name="tool-t")).structured["status"] \
        == "passed"


async def test_test_log_is_scrubbed(bed):
    bed.sandbox.status, bed.sandbox.log = "failed", "token ghp_" + "A1b2" * 9 + " leaked"
    await call(bed, "connectors_scaffold", name="tool-s", language="node", purpose="p")
    r = await call(bed, "connectors_test", name="tool-s")
    assert r.structured["status"] == "failed" and "ghp_A1b2" not in r.structured["log"]


# ------------------------------------------------------------------ install review
async def test_install_files_a_review_with_the_full_diff_then_needs_the_factor(bed):
    await call(bed, "connectors_scaffold", name="tool-i", language="python", purpose="p")
    await call(bed, "connectors_write_file", name="tool-i", path="src/tool_i_connector/x.py",
               content="VALUE = 42\n")
    r = await call(bed, "connectors_install", name="tool-i")
    assert not r.is_error and r.structured["status"] == "pending_review"
    rid = r.structured["review_id"]
    rev = bed.mgr.review(rid)
    assert "VALUE = 42" in rev.diff and rev.base_sha is None and rev.kind == "ai"
    assert rev.manifest["source"]["path"] == f"ai/tool-i-{rev.sha256[:12]}"
    assert (bed.tmp / "sources" / f"{rev.manifest['source']['path']}.tar.gz").is_file()
    item = next(iter(bed.inbox.items.values()))
    assert item.topic == "scaffold.install" and item.body["review_id"] == rid
    # later writes do not change what the owner reviews
    await call(bed, "connectors_write_file", name="tool-i", path="src/tool_i_connector/x.py",
               content="VALUE = 666\n")
    with pytest.raises(ScaffoldRefused, match="approval_required"):
        await bed.mgr.approve(rid)
    wrong = await bed.approvals.approve("connector.install", "sr_other", bed.passkey)
    with pytest.raises(ScaffoldRefused, match="approval_invalid"):
        await bed.mgr.approve(rid, wrong)
    token = await bed.approvals.approve("connector.install", rid, bed.passkey)
    done = await bed.mgr.approve(rid, token)
    assert done.status == "installed" and bed.installed.calls[0][0] == rid
    assert (await bed.mgr.get("tool-i")).approved_sha == rev.head_sha
    assert next(iter(bed.inbox.items.values())).status == "answered"
    # the second version diffs against the approved commit only
    r2 = await call(bed, "connectors_install", name="tool-i")
    rev2 = bed.mgr.review(r2.structured["review_id"])
    assert rev2.base_sha == rev.head_sha and "VALUE = 666" in rev2.diff
    assert "selfmcp.connector.yaml" not in rev2.diff


async def test_reject(bed):
    await call(bed, "connectors_scaffold", name="tool-r", language="node", purpose="p")
    rid = (await call(bed, "connectors_install", name="tool-r")).structured["review_id"]
    assert (await bed.mgr.reject(rid)).status == "rejected"
    with pytest.raises(ScaffoldRefused, match="not_pending"):
        await bed.mgr.approve(rid, None)


# ------------------------------------------------------------------ push
def folder(tmp: Path, cid: str = "my-tool") -> Path:
    d = tmp / "push-src"
    (d / "src").mkdir(parents=True)
    (d / "selfmcp.connector.yaml").write_text(yaml.safe_dump({
        "schema": "selfmcp.connector/v1", "id": cid, "title": "Mine",
        "source": {"kind": "local", "path": "ignored", "build": "python",
                   "install_scripts": True}}))
    (d / "src" / "main.py").write_text("print(1)\n")
    (d / "node_modules").mkdir()
    (d / "node_modules" / "junk.js").write_text("x")
    return d


async def test_push_files_a_user_review(bed):
    data = pack_folder(folder(bed.tmp))
    assert "node_modules/junk.js" not in check_tarball(data, max_bytes=1 << 20)
    rid = await bed.mgr.push(data, principal_id="owner")
    rev = bed.mgr.review(rid)
    assert rev.kind == "user" and rev.summary()["install_scripts"] is True
    assert rev.manifest["source"]["path"].startswith("user/my-tool-")
    with pytest.raises(ScaffoldRefused, match="bad_manifest"):
        await bed.mgr.push(_tgz({"README.md": b"x"}), principal_id="owner")
    with pytest.raises(ScaffoldRefused, match="bad_path"):
        await bed.mgr.push(_tgz({"../x": b"x", "selfmcp.connector.yaml": b"id: a\n"}),
                           principal_id="owner")


def _tgz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_push_route_needs_owner_token_with_connectors_write(bed):
    owner_ok = principal(scopes=frozenset({"connectors:write"}))
    tokens = {"t-ok": owner_ok, "t-mcp": principal(), "t-read": principal(
        scopes=frozenset({"notes:read"})), "t-guest": guest()}

    async def verify(tok: str):
        return tokens.get(tok)

    app = FastAPI()
    app.include_router(build_push_router(
        verify, lambda data: bed.mgr.push(data, principal_id="owner"),
        review_url=lambda rid: f"https://panel.example/inbox#{rid}"))
    transport = httpx.ASGITransport(app=app)
    src = folder(bed.tmp)
    res = await push_folder(src, "http://test", "t-ok", transport=transport)
    assert res["status"] == "pending_review" and res["review_id"].startswith("sr_")
    assert (await push_folder(src, "http://test", "t-mcp", transport=transport))["review_id"]
    for tok, code in (("t-read", "insufficient_scope"), ("t-guest", "insufficient_scope"),
                      ("nope", "unauthorized")):
        with pytest.raises(ScaffoldRefused, match=code):
            await push_folder(src, "http://test", tok, transport=transport)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/connectors/push", content=b"x",
                         headers={"Authorization": "Bearer t-ok", "Content-Length": "abc"})
    assert r.status_code == 400


# ------------------------------------------------------------------ registries
async def test_registry_allow_needs_the_factor(bed):
    reg = RegistryAllow(bed.mgr.store, approvals=bed.approvals, clock=bed.clock)
    assert not await reg.allowed("quay.example.net/acme/tool:1")
    assert await reg.allowed("ghcr.io/acme/tool:1")  # the default mirror list
    with pytest.raises(ScaffoldRefused, match="approval_required"):
        await reg.allow("quay.example.net")
    for bad in ("ghcr.io", "acme", "a/b"):
        with pytest.raises(ScaffoldRefused, match="bad_host"):
            await reg.allow(bad, None)
    tok = await bed.approvals.approve("registry.allow", "quay.example.net", bed.passkey)
    await reg.allow("quay.example.net", tok)
    assert await reg.allowed("quay.example.net/acme/tool@sha256:" + "a" * 64)
    assert await reg.revoke("quay.example.net") and not await reg.approved()


@pytest.mark.parametrize("content", [
    "requests==2.0\n",
    "requests\n",
    "-i https://index.example.org/simple\n",
    "--extra-index-url https://index.example.org/simple\n",
    "-e .\n",
    "x @ https://files.example.org/x.whl --hash=sha256:" + "a" * 64 + "\n",
])
async def test_ai_requirements_need_hashes_and_no_options(bed, content):
    await call(bed, "connectors_scaffold", name="tool-q", language="python", purpose="p")
    r = await call(bed, "connectors_write_file", name="tool-q", path="requirements.txt",
                   content=content)
    assert r.is_error and r.structured["error"] == "bad_requirements"
    ok = await call(bed, "connectors_write_file", name="tool-q", path="requirements.txt",
                    content="anyio==4.16.0 \\\n    --hash=sha256:" + "b" * 64 + "\n")
    assert not ok.is_error, ok.content
