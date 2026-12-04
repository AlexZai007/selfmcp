"""Local mode phases and a whole ``start --local`` run through the daemon: fake Docker,
fake owner server, scripted phases for the other workstreams."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from wizard_fakes import FakeOwnerApi, FakeRunner, mac_host, owner_script, windows_host

from selfmcp_installer.contracts import PHASE_ORDER
from selfmcp_installer.contracts.phase import PhaseFailed, step
from selfmcp_installer.contracts.state import dump_state
from selfmcp_installer.daemon import Completed, Daemon, FlowContext, SelfmcpHome, collect_phases
from selfmcp_installer.localmode.phases import (
    LocalPreflightPhase,
    LocalProvisionPhase,
    LocalSetupToken,
)
from selfmcp_installer.localmode.stack import PROJECT, pick_port
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, new_state

pytestmark = pytest.mark.m5
GB = 1024**3


def bundle(tmp_path: Path) -> Path:
    b = tmp_path / "bundle"
    b.mkdir(exist_ok=True)
    for name in ("compose.yaml", "compose.vaultd.yaml", "compose.peers.yaml"):
        (b / name).write_text("services: {}\n")
    return b


def docker_runner(token: str = "", up_rc: int = 0) -> FakeRunner:
    # the vault tables belong to the owner until db-role ran, then to vaultd's role
    owner = ["selfmcp"]

    def compose(argv: list[str]) -> Completed:
        if "setup-token" in argv:
            return Completed(0, token.encode() + b"\n")
        if "psql" in argv:
            return Completed(0, owner[0].encode() + b"\n")
        if "/bin/sh" in argv:  # selfmcp-vaultd db-role
            owner[0] = "selfmcp_vault"
            return Completed(0)
        return Completed(up_rc, b"", b"pull access denied\n")

    info = {"OSType": "linux", "OperatingSystem": "Docker Desktop", "MemTotal": 8 * GB,
            "ServerVersion": "28.3.0", "KernelVersion": "x-microsoft-standard-WSL2"}
    return FakeRunner({
        ("docker", "info"): Completed(0, json.dumps(info).encode()),
        ("docker", "compose", "version"): Completed(0, b"2.39.1"),
        ("wsl", "--status"): Completed(0, b"Default Version: 2"),
        ("docker", "compose", "-p"): compose,
    })


def make_ctx(tmp_path: Path, r: FakeRunner, *, kind: str = "macos",
             health: list[int] | None = None, **extra: Any) -> FlowContext:
    make = windows_host if kind == "windows" else mac_host
    host = make(tmp_path, r, which=lambda n: "docker" if n == "docker" else None)
    home = SelfmcpHome.of(host)
    home.ensure()
    codes = list(health or [200])

    async def http_get(url: str) -> int:
        assert url.startswith("http://127.0.0.1:") and url.endswith("/healthz")
        return codes.pop(0) if len(codes) > 1 else codes[0]

    big = type(host)
    free_host = type("H", (big,), {"disk_free": lambda self, p: 100 * GB})(
        **{f: getattr(host, f) for f in ("kind", "env", "runner", "which", "python")})
    home = SelfmcpHome(home.root, free_host)
    return FlowContext(host=free_host, home=home, installer_version="0",
                       bundle_dir=bundle(tmp_path), app_image="selfmcp-app:test",
                       vaultd_image="selfmcp-vaultd:test",
                       extra={"http_get": http_get, "port_free": lambda p: p != 8765,
                              **extra})


def test_pick_port_skips_busy() -> None:
    assert pick_port(8765, free=lambda p: p > 8766) == 8767
    with pytest.raises(PhaseFailed):
        pick_port(8765, free=lambda p: False, tries=3)


@pytest.mark.parametrize("kind", ["macos", "windows"])
async def test_preflight_then_provision(tmp_path: Path, kind: str) -> None:
    r = docker_runner()
    ctx = make_ctx(tmp_path, r, kind=kind, health=[0, 503, 200])
    st = new_state(kind, mode="local").touch(target=new_state(mode="local").target.model_copy(
        update={"local_port": None}))
    wiz = FakeWizard()
    st = await step(LocalPreflightPhase(ctx), st, wiz)
    assert st.phases["preflight"].status == "done"
    assert st.target.local_port == 8766  # 8765 was busy
    st = await step(LocalProvisionPhase(ctx, poll=0.001), st, wiz)
    assert st.phases["provision"].status == "done", st.phases["provision"].message
    assert st.target.canonical_url == "http://127.0.0.1:8766/mcp"
    up = next(a for a in r.argvs("docker") if "up" in a)
    assert up[:4] == ["docker", "compose", "-p", PROJECT] and PROJECT not in (
        "selfmcp-local", "selfmcp-demo")
    assert up[-3:] == ["up", "-d", "--remove-orphans"]
    env_file = ctx.home.root / "local" / "local.env"
    text = env_file.read_text()
    assert "COMPOSE_PROFILES=local" in text and "SELFMCP_LOCAL_PORT=8766" in text
    assert "SELFMCP_APP_IMAGE=selfmcp-app:test" in text
    if os.name != "nt":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    if kind == "windows":
        assert any(a[0] == "icacls" for a in r.argvs())


async def test_provision_failure_is_needs_user(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, docker_runner(up_rc=1))
    st = await step(LocalProvisionPhase(ctx), new_state(mode="local"), FakeWizard())
    assert st.phases["provision"].status == "needs_user"
    assert "pull access denied" in (st.phases["provision"].message or "")


async def test_provision_never_healthy(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, docker_runner(), health=[0])
    p = LocalProvisionPhase(ctx, wait=0.02, poll=0.005)
    st = await step(p, new_state(mode="local"), FakeWizard())
    assert st.phases["provision"].status == "needs_user"
    assert "did not become ready" in (st.phases["provision"].message or "")


async def test_missing_bundle_fails(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, docker_runner())
    ctx.bundle_dir = tmp_path / "nowhere"
    import selfmcp_installer.localmode.phases as lp

    orig = lp.repo_bundle
    lp.repo_bundle = lambda: None  # type: ignore[assignment]
    try:
        st = await step(LocalProvisionPhase(ctx), new_state(mode="local"), FakeWizard())
    finally:
        lp.repo_bundle = orig
    assert st.phases["provision"].status == "failed"


async def test_setup_token_from_the_app_container(tmp_path: Path) -> None:
    token = "st-" + "x9" * 16
    r = docker_runner(token=token)
    ctx = make_ctx(tmp_path, r)
    ctx.home.save(new_state(mode="local"))
    got = await LocalSetupToken(ctx)()
    assert got.get_secret_value() == token
    call = next(a for a in r.argvs("docker") if "setup-token" in a)
    assert call[-6:] == ["exec", "-T", "app", "selfmcp", "admin", "setup-token"]
    bad = make_ctx(tmp_path / "b", docker_runner(token=""))
    bad.home.save(new_state(mode="local"))
    with pytest.raises(PhaseFailed):
        await LocalSetupToken(bad)()


@pytest.mark.parametrize("kind", ["macos", "windows"])
async def test_whole_local_install_reaches_done(tmp_path: Path, kind: str) -> None:
    api = FakeOwnerApi()
    ctx = make_ctx(tmp_path, docker_runner(), kind=kind, owner_api=api)

    class Sink:
        def __init__(self) -> None:
            self.data: dict[str, bytes] = {}

        def offer(self, filename: str, data: bytes, media_type: str) -> str:
            self.data["/download/k"] = data
            return "/download/k"

    sink = Sink()
    ctx.downloads = sink
    mine = collect_phases(ctx, "local", providers=())
    others = [ScriptedPhase(p) for p in PHASE_ORDER
              if p not in {m.id for m in mine} | {"ssh"}]
    script = owner_script(api=api) | {"recovery_kit.save": {"saved": True}}
    wiz = FakeWizard(answers=script)
    st = new_state(kind, mode="local")
    ctx.home.save(st)
    out = await asyncio.wait_for(
        Daemon(ctx, wiz, [*mine, *others], poll=0.01, idle_limit=0.05).run(st), 10)
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()}
    assert out.phases["ssh"].status == "skipped"
    assert out.target.canonical_url == "http://127.0.0.1:8766/mcp"
    assert sink.data["/download/k"].startswith(b"%PDF")
    raw = dump_state(out).decode() + ctx.home.log_path.read_text()
    for s in script["owner.password"].values():
        if isinstance(s, SecretStr):
            assert s.get_secret_value() not in raw
    assert ctx.kit.recovery_phrase is None


def test_shipped_bundle_is_found_before_the_checkout(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_installer.localmode import stack

    b = bundle(tmp_path)
    monkeypatch.setattr(stack, "packaged_bundle", lambda: b)
    assert stack.repo_bundle() == b
    monkeypatch.setattr(stack, "packaged_bundle", lambda: None)
    found = stack.repo_bundle()  # this source checkout
    assert found is not None and (found / "compose.yaml").is_file()


def test_wheel_ships_the_deploy_bundle() -> None:
    """pyproject force-includes deploy/ files under selfmcp_installer/_deploy; every
    listed source exists and no dev env folder is shipped."""
    import tomllib

    root = Path(__file__).resolve().parents[2]
    cfg = tomllib.loads((root / "pyproject.toml").read_text())
    inc = cfg["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for src, dest in inc.items():
        assert (root / src).exists(), src
        assert dest.startswith(("selfmcp_installer/_deploy/", "selfmcp_installer/_catalog/"))
        assert ".local" not in src and ".demo" not in src and not src.endswith(".env")
    shipped = {Path(d).name for d in inc.values() if "/_deploy/" in d}
    assert {"compose.yaml", "app-start.sh", "db-migrate.sh", "local-bootstrap.sh",
            "Caddyfile.tmpl", "compose.vaultd.yaml", "compose.peers.yaml"} <= shipped


async def test_no_app_image_is_needs_user_not_a_dev_tag(tmp_path: Path) -> None:
    r = docker_runner()
    ctx = make_ctx(tmp_path, r)
    ctx.app_image = None
    st = new_state(mode="local").touch(target=new_state(mode="local").target.model_copy(
        update={"local_port": 8766}))
    out = await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    assert out.phases["provision"].status == "needs_user"
    assert "--app-image" in (out.phases["provision"].message or "")
    assert not [a for a in r.argvs("docker") if "up" in a]


async def test_resumed_daemon_reuses_the_image_from_local_env(tmp_path: Path) -> None:
    r = docker_runner()
    ctx = make_ctx(tmp_path, r)
    st = new_state(mode="local").touch(target=new_state(mode="local").target.model_copy(
        update={"local_port": 8766}))
    await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    ctx.app_image = None  # a new daemon started by `resume` without --app-image
    out = await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    assert out.phases["provision"].status == "done"


async def test_local_stack_runs_vaultd_with_its_own_role(tmp_path: Path) -> None:
    """ADR 0073 #2: the vaultd overlays are part of the Local stack; once the app migrated,
    the vault tables go to vaultd's own role (owner URL on stdin, never an argument),
    vaultd is recreated with it and waited for; a second run changes nothing."""
    r = docker_runner()
    ctx = make_ctx(tmp_path, r)
    st = new_state(mode="local").touch(target=new_state(mode="local").target.model_copy(
        update={"local_port": 8766}))
    out = await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    assert out.phases["provision"].status == "done", out.phases["provision"].message
    up = next(a for a in r.argvs("docker") if "--remove-orphans" in a)
    files = [up[i + 1] for i, a in enumerate(up) if a == "-f"]
    assert [Path(f).name for f in files] == ["compose.yaml", "compose.vaultd.yaml",
                                             "compose.peers.yaml"]
    env = (ctx.home.root / "local" / "local.env").read_text()
    from selfmcp_installer.provision.render import parse_env

    vals = parse_env(env)
    assert vals["SELFMCP_VAULTD_IMAGE"] == "selfmcp-vaultd:test"
    assert vals["SELFMCP_VAULTD_DATABASE_URL"].startswith("postgresql://selfmcp_vault:")
    assert vals["SELFMCP_VAULTD_DB_PASSWORD"] not in (vals["POSTGRES_PASSWORD"],
                                                     vals["SELFMCP_APP_DB_PASSWORD"])
    role = [(a, i) for a, i in r.calls if "/bin/sh" in a]
    assert len(role) == 1
    _argv, stdin = role[0]
    assert stdin is not None and vals["POSTGRES_PASSWORD"].encode() in stdin
    assert not any(vals["POSTGRES_PASSWORD"] in part for cmd, _ in r.calls for part in cmd)
    assert any(a[-4:] == ["up", "-d", "--wait", "vaultd"] for a in r.argvs("docker"))
    n = len(r.calls)
    again = await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    assert again.phases["provision"].status == "done"
    assert not [a for a, _ in r.calls[n:] if "/bin/sh" in a]
    assert parse_env((ctx.home.root / "local" / "local.env").read_text()) == vals


async def test_no_vaultd_image_is_needs_user(tmp_path: Path) -> None:
    r = docker_runner()
    ctx = make_ctx(tmp_path, r)
    ctx.vaultd_image = None
    st = new_state(mode="local").touch(target=new_state(mode="local").target.model_copy(
        update={"local_port": 8766}))
    out = await step(LocalProvisionPhase(ctx, wait=0.05, poll=0.01), st, FakeWizard())
    assert out.phases["provision"].status == "needs_user"
    assert "--vaultd-image" in (out.phases["provision"].message or "")
    assert not [a for a in r.argvs("docker") if "up" in a]
