"""Phases 1, 3, 4 for the install daemon (ADR 0064), on any host: Windows behaviour runs
through ``Host(kind="windows")`` and ``PureWindowsPath``; SSH against an in-process
asyncssh server; provisioning itself is stubbed (``tests/e2e/install`` runs it for real).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

import asyncssh
import pytest
from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser, PhaseFailed, step
from selfmcp_installer.daemon import Completed, FlowContext, Host, SelfmcpHome
from selfmcp_installer.provision import ProvisionReport, StepResult
from selfmcp_installer.provision import phase_set as ps
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.report import NeedsUser as ProvisionNeedsUser
from selfmcp_installer.ssh import KnownHosts
from selfmcp_installer.testing.fakes import FakeWizard, new_state

pytestmark = pytest.mark.m5
PASSWORD = "unit-test-password"


def runner_for(outputs: dict[str, str]) -> Any:
    def run(argv: Any, *, input: bytes | None = None, timeout: float = 60.0) -> Completed:
        for key, out in outputs.items():
            if key in " ".join(argv):
                return Completed(0, out.encode())
        return Completed(127, b"", b"not found")
    return run


def flow_ctx(tmp_path: Path, kind: str = "macos", **kw: Any) -> FlowContext:
    env = ({"USERPROFILE": str(tmp_path), "USERNAME": "owner"} if kind == "windows"
           else {"HOME": str(tmp_path), "USER": "owner"})
    host = Host(kind=kind, env=env,  # type: ignore[arg-type]
                runner=runner_for({"sw_vers": "14.6.1\n",
                                   "ver": "Microsoft Windows [Version 10.0.22631.4460]\n"}),
                which=lambda _: None)
    home = SelfmcpHome.of(host)
    home.root.mkdir(parents=True, exist_ok=True)
    return FlowContext(host=host, home=home, installer_version="0.1.0.dev0", **kw)


# ---------------------------------------------------------------- phase 1
def test_uvx_path_per_os() -> None:
    assert str(ps.uvx_path("windows", PureWindowsPath(r"C:\Users\owner"))) == \
        r"C:\Users\owner\.local\bin\uvx.exe"
    assert str(ps.uvx_path("macos", Path("/Users/owner"))) == "/Users/owner/.local/bin/uvx"


@pytest.mark.parametrize(("kind", "out", "ok", "text"), [
    ("macos", "14.6.1", True, "macOS 14.6.1"),
    ("macos", "12.7", False, "macOS 12.7"),
    ("windows", "Microsoft Windows [Version 10.0.22631.4460]", True, "Windows 11"),
    ("windows", "Microsoft Windows [Version 10.0.19045.5131]", False, "Windows 10 or older"),
])
def test_os_check(kind: str, out: str, ok: bool, text: str) -> None:
    host = Host(kind=kind, env={}, runner=runner_for({"sw_vers": out, "ver": out}))  # type: ignore[arg-type]
    got, desc = ps.os_check(host)
    assert got is ok and desc.startswith(text)


async def _listener() -> tuple[asyncio.AbstractServer, int]:
    async def handle(_: Any, w: asyncio.StreamWriter) -> None:
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize("kind", ["macos", "windows"])
async def test_preflight_passes_and_records_facts(tmp_path: Path, kind: str) -> None:
    server, port = await _listener()
    try:
        state = new_state("windows" if kind == "windows" else "macos", host="127.0.0.1")
        state = state.touch(target=state.target.model_copy(update={"ssh_port": port}))
        wiz = FakeWizard()
        out = await step(ps.PreflightPhase(flow_ctx(tmp_path, kind)), state, wiz)
    finally:
        server.close()
    rec = out.phases["preflight"]
    assert rec.status == "done" and rec.detail["ssh_reachable"] is True
    assert rec.detail["os_supported"] is True
    assert any("uv not found" in line and ("uvx.exe" in line) == (kind == "windows")
               for line in wiz.lines)


async def test_preflight_sandbox_without_network_is_needs_user(tmp_path: Path) -> None:
    state = new_state(host="127.0.0.1")
    state = state.touch(target=state.target.model_copy(update={"ssh_port": 1}))
    out = await step(ps.PreflightPhase(flow_ctx(tmp_path)), state, FakeWizard())
    rec = out.phases["preflight"]
    assert rec.status == "needs_user" and "approve the installer command with network" in \
        (rec.message or "")


async def test_preflight_low_disk(tmp_path: Path) -> None:
    @dataclass(frozen=True)
    class Tiny(Host):
        def disk_free(self, path: Path) -> int:
            return 10 * 1024**2

    ctx = flow_ctx(tmp_path)
    ctx.host = Tiny(kind="macos", env=dict(ctx.host.env), runner=ctx.host.runner)
    with pytest.raises(NeedsUser, match="1 GB"):
        await ps.PreflightPhase(ctx).run(new_state(mode="local"), FakeWizard())


# ---------------------------------------------------------------- phase 3
@dataclass
class Bed:
    port: int = 0
    host_key: asyncssh.SSHKey = field(
        default_factory=lambda: asyncssh.generate_private_key("ssh-ed25519"))
    authorized: list[bytes] = field(default_factory=list)
    password_tries: list[tuple[str, bool]] = field(default_factory=list)
    known_hosts: Path | None = None
    root_keys: list[bytes] = field(default_factory=list)  # provider-installed owner keys
    key_tries: list[str] = field(default_factory=list)


@pytest.fixture
async def bed(tmp_path: Path) -> AsyncIterator[Bed]:
    b = Bed(known_hosts=tmp_path / ".selfmcp" / "known_hosts")

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return True

        def validate_password(self, username: str, password: str) -> bool:
            # TOFU: the key the owner saw is recorded before the password is sent
            recorded = b.known_hosts is not None and b.known_hosts.exists()
            b.password_tries.append((password, recorded))
            return username == "root" and password == PASSWORD

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
            b.key_tries.append(username)
            if username == "root":
                return key.public_data in b.root_keys
            return username == "selfmcp" and key.public_data in b.authorized

    def process(proc: asyncssh.SSHServerProcess[str]) -> None:
        proc.exit(0)

    acceptor = await asyncssh.create_server(Server, "127.0.0.1", 0,
                                            server_host_keys=[b.host_key],
                                            process_factory=process)
    b.port = acceptor.sockets[0].getsockname()[1]
    yield b
    acceptor.close()
    await acceptor.wait_closed()


@pytest.fixture
def stub_server_steps(monkeypatch: pytest.MonkeyPatch, bed: Bed) -> list[str]:
    calls: list[str] = []

    async def preflight(ctx: st.StepContext) -> StepResult:
        calls.append(f"preflight:{ctx.remote.user}")
        return StepResult("preflight", "ok")

    async def admin_user(ctx: st.StepContext, pubkey: str) -> StepResult:
        calls.append("admin_user")
        bed.authorized.append(asyncssh.import_public_key(pubkey).public_data)
        return StepResult("admin_user", "changed")

    async def container(remote: Any) -> bool:
        return True

    monkeypatch.setattr(st, "preflight", preflight)
    monkeypatch.setattr(st, "admin_user", admin_user)
    monkeypatch.setattr(st, "detect_container", container)
    return calls


def cloud_state(bed: Bed) -> Any:
    state = new_state(host="127.0.0.1")
    return state.touch(target=state.target.model_copy(update={"ssh_port": bed.port}))


def ssh_phase(tmp_path: Path, **kw: Any) -> ps.SshPhase:
    ctx = flow_ctx(tmp_path, **kw)
    return ps.SshPhase(ctx, ps.Settings.of(ctx))


async def test_ssh_first_run_shows_fingerprint_then_key_only(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    phase = ssh_phase(tmp_path)
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "match", "domain": "Hub.Example.org",
                                      "password": SecretStr(PASSWORD)}})
    out = await step(phase, cloud_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "done", rec.message
    fp = str(bed.host_key.get_fingerprint("sha256"))
    assert wiz.asked[0].field("fingerprint").default == fp
    assert out.target.host_fingerprint == fp
    assert rec.detail["key_login"] is True and rec.detail["domain"] == "hub.example.org"
    assert bed.password_tries == [(PASSWORD, True)]  # host key recorded first
    assert stub_server_steps == ["preflight:root", "admin_user"]
    assert phase.check(out)
    assert PASSWORD not in out.model_dump_json()

    # Resume with a new daemon: key login, no form, no password.
    again = ssh_phase(tmp_path)
    wiz2 = FakeWizard()
    out2 = await again.run(cloud_state(bed), wiz2)
    assert wiz2.asked == [] and out2.phases["ssh"].detail["key_login"] is True
    assert len(bed.password_tries) == 1


async def test_ssh_password_from_stdin_still_confirms_identity(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    phase = ssh_phase(tmp_path, ssh_password=SecretStr(PASSWORD))
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check"}})
    out = await step(phase, cloud_state(bed), wiz)
    assert out.phases["ssh"].status == "done"
    names = [f.name for f in wiz.asked[0].fields]
    assert "password" not in names and "fingerprint_ok" in names
    assert phase.ctx.ssh_password is None  # used once, then dropped from memory


async def test_ssh_wrong_password_retries_then_needs_user(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    wrong = {"fingerprint_ok": "match", "password": SecretStr("nope")}
    retry = {"password": SecretStr("still-nope")}
    wiz = FakeWizard(answers={"ssh": [wrong, retry, retry]})
    out = await step(ssh_phase(tmp_path), cloud_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "needs_user" and "refused the SSH password" in (rec.message or "")
    assert len(bed.password_tries) == 3
    assert "fingerprint_ok" not in [f.name for f in wiz.asked[1].fields]  # asked once


def owner_key(tmp_path: Path) -> tuple[Path, asyncssh.SSHKey]:
    """The owner's own key, as a provider put it on root (no root password)."""
    from selfmcp_installer.ssh import ensure_keypair

    path = tmp_path / "owner_ed25519"
    return path, ensure_keypair(path)


async def test_ssh_key_only_provider_needs_no_password(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    """ADR 0086: root accepts only the owner's key; --ssh-key logs in with it once, the
    admin user gets the same key, and no password is ever asked or sent."""
    path, key = owner_key(tmp_path)
    bed.root_keys.append(key.public_data)
    phase = ssh_phase(tmp_path, ssh_key_path=path)
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check"}})
    out = await step(phase, cloud_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "done", rec.message
    assert rec.detail["initial_login"] == "key" and rec.detail["key_login"] is True
    assert "password" not in [f.name for f in wiz.asked[0].fields]
    assert len(wiz.asked) == 1 and bed.password_tries == []
    assert stub_server_steps == ["preflight:root", "admin_user"]
    assert bed.authorized == [key.public_data]
    # the host key was recorded before the key was offered
    assert bed.key_tries[0] == "root"
    assert KnownHosts(tmp_path / ".selfmcp" / "known_hosts").lookup("127.0.0.1", bed.port)


async def test_ssh_key_refused_for_root_falls_back_to_password(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    path, _ = owner_key(tmp_path)  # not on the server
    phase = ssh_phase(tmp_path, ssh_key_path=path)
    wiz = FakeWizard(answers={"ssh": [{"fingerprint_ok": "match"},
                                      {"password": SecretStr(PASSWORD)}]})
    out = await step(phase, cloud_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "done", rec.message
    assert rec.detail["initial_login"] == "password"
    assert "password" not in [f.name for f in wiz.asked[0].fields]
    assert "password" in [f.name for f in wiz.asked[1].fields]
    assert "refused the key for root" in " ".join(wiz.lines)
    assert bed.password_tries == [(PASSWORD, True)]


async def test_ssh_key_path_missing_is_not_tried_first(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    """A --ssh-key path that does not exist gets a fresh key, which no provider knows:
    the password is asked at once instead of offering that key to root."""
    phase = ssh_phase(tmp_path, ssh_key_path=tmp_path / "missing_ed25519")
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "match",
                                      "password": SecretStr(PASSWORD)}})
    out = await step(phase, cloud_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "done", rec.message
    assert rec.detail["initial_login"] == "password"
    assert "password" in [f.name for f in wiz.asked[0].fields]
    assert "root" not in bed.key_tries[:1]


async def test_ssh_key_with_passphrase_asks_plainly(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    path = tmp_path / "locked_ed25519"
    key = asyncssh.generate_private_key("ssh-ed25519")
    path.write_bytes(key.export_private_key("pkcs8-pem", passphrase="pass-" + "phrase"))
    out = await step(ssh_phase(tmp_path, ssh_key_path=path), cloud_state(bed),
                     FakeWizard(answers={"ssh": {"fingerprint_ok": "match"}}))
    rec = out.phases["ssh"]
    assert rec.status == "needs_user" and "passphrase" in (rec.message or "")
    assert bed.password_tries == [] and bed.key_tries == []


async def test_ssh_mismatch_stops_before_sending_anything(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str]) -> None:
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "different",
                                      "password": SecretStr(PASSWORD)}})
    out = await step(ssh_phase(tmp_path), cloud_state(bed), wiz)
    assert out.phases["ssh"].status == "failed"
    assert bed.password_tries == [] and not (tmp_path / ".selfmcp" / "known_hosts").exists()


async def test_ssh_changed_host_key_needs_user(tmp_path: Path, bed: Bed,
                                              stub_server_steps: list[str]) -> None:
    known = KnownHosts(tmp_path / ".selfmcp" / "known_hosts")
    known.record("127.0.0.1", bed.port, asyncssh.generate_private_key("ssh-ed25519"))
    out = await step(ssh_phase(tmp_path), cloud_state(bed), FakeWizard())
    rec = out.phases["ssh"]
    assert rec.status == "needs_user" and "--reset-host-key" in (rec.message or "")
    reset = ssh_phase(tmp_path, reset_host_key=True)
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "match",
                                      "password": SecretStr(PASSWORD)}})
    assert (await step(reset, cloud_state(bed), wiz)).phases["ssh"].status == "done"
    assert "forgot the recorded server identity" in " ".join(wiz.lines)
    assert bed.password_tries == [(PASSWORD, True)]


async def test_ssh_unreachable_is_needs_user(tmp_path: Path) -> None:
    state = new_state(host="127.0.0.1")
    state = state.touch(target=state.target.model_copy(update={"ssh_port": 1}))
    out = await step(ssh_phase(tmp_path), state, FakeWizard())
    assert out.phases["ssh"].status == "needs_user"


# ---------------------------------------------------------------- phase 4
async def test_provision_phase_records_the_canonical_url(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake(cfg: Any, *, server_copy: Any = None, **_: Any) -> ProvisionReport:
        seen["cfg"], seen["copy"] = cfg, server_copy
        rep = ProvisionReport(env=cfg.env, url="https://192-0-2-10.sslip.io",
                              hostname_kind="sslip", notes=["hub.example.org points away"])
        rep.add(StepResult("docker", "changed"))
        rep.add(StepResult("sshd_hardening", "ok"))
        return rep

    monkeypatch.setattr(ps, "provision", fake)
    ctx = flow_ctx(tmp_path, app_image="selfmcp-app:test")
    ctx.extra["provision"] = {"env": "fakevps", "public_ip": "192.0.2.10"}
    phase = ps.ProvisionPhase(ctx, ps.Settings.of(ctx))
    state = new_state(host="192.0.2.10").with_phase("ssh", detail={"domain":
                                                                   "hub.example.org"})
    wiz = FakeWizard()
    out = await step(phase, state, wiz)
    assert out.phases["provision"].status == "done"
    assert out.target.canonical_url == "https://192-0-2-10.sslip.io/mcp"
    cfg = seen["cfg"]
    assert cfg.password is None and cfg.site_address == "hub.example.org"
    assert cfg.images["app"].ref == "selfmcp-app:test" and cfg.vault
    assert seen["copy"]["install_id"] == str(state.install_id)
    assert out.phases["provision"].detail["password_auth_disabled"] is True  # recovery kit
    assert any("points away" in line for line in wiz.lines)


async def test_provision_phase_maps_needs_user_and_errors(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ports(cfg: Any, **_: Any) -> ProvisionReport:
        raise ProvisionNeedsUser("open ports 80 and 443")

    async def broken(cfg: Any, **_: Any) -> ProvisionReport:
        raise st.ProvisionError("Docker Engine 24.0 is too old")

    ctx = flow_ctx(tmp_path)
    ctx.extra["provision"] = {"release_feed": ""}  # no release: the :dev defaults
    phase = ps.ProvisionPhase(ctx, ps.Settings.of(ctx))
    # Default images are local :dev tags a server cannot pull: refused before any work.
    out = await step(phase, new_state(), FakeWizard())
    assert out.phases["provision"].status == "failed"
    assert "published images for app, vaultd" in (out.phases["provision"].message or "")
    ctx.extra["provision"] = {"images": {"app": {"ref": "registry.example.org/app:1"},
                                         "vaultd": {"ref": "registry.example.org/vd:1"}}}
    phase = ps.ProvisionPhase(ctx, ps.Settings.of(ctx))
    monkeypatch.setattr(ps, "provision", ports)
    out = await step(phase, new_state(), FakeWizard())
    assert out.phases["provision"].status == "needs_user"
    monkeypatch.setattr(ps, "provision", broken)
    out = await step(phase, new_state(), FakeWizard())
    assert out.phases["provision"].status == "failed" and "too old" in \
        (out.phases["provision"].message or "")


def test_settings_refuse_bad_overrides(tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path)
    ctx.extra["provision"] = {"dns_overrides": {"a.example.org": "192.0.2.1"}}  # prod
    with pytest.raises(PhaseFailed, match="test-only"):
        ps.Settings.of(ctx).config(new_state())


def test_phases_wire_the_daemon_seams_for_cloud_only(tmp_path: Path) -> None:
    cloud = flow_ctx(tmp_path / "c")
    cloud.home.save(new_state())
    got = ps.phases(cloud)
    assert [p.id for p in got] == ["preflight", "ssh", "provision"]
    assert isinstance(cloud.server_state, ps.SshServerState)
    assert isinstance(cloud.setup_token, ps.SshSetupToken)
    local = flow_ctx(tmp_path / "l")
    local.home.save(new_state(mode="local"))
    ps.phases(local)
    assert local.server_state is None and local.setup_token is None


async def test_server_state_store_without_a_server_is_quiet(tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path)
    ctx.home.save(new_state(host="127.0.0.1"))
    store = ps.SshServerState(ctx, ps.Settings.of(ctx))
    assert await store.pull() is None  # no key, no known host yet
    await store.push({"schema": "selfmcp.install-state"})
    with pytest.raises(PhaseFailed):
        await ps.SshSetupToken(store)()


# ---------------------------------------------------------------- on the server (ADR 0107)
def here_state(bed: Bed) -> Any:
    state = new_state(host="127.0.0.1")
    return state.touch(target=state.target.model_copy(update={
        "ssh_port": bed.port, "on_server": True, "public_ip": "203.0.113.10"}))


def own_key(monkeypatch: pytest.MonkeyPatch, key: asyncssh.SSHKey) -> None:
    from selfmcp_installer.provision import here

    words = tuple(key.export_public_key("openssh").decode().split()[:2])
    monkeypatch.setattr(here, "own_host_keys", lambda *a: {words})


async def test_on_server_needs_no_password_and_no_question(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    """``start --here``: this machine's sshd on 127.0.0.1, its host key checked against
    /etc/ssh, the admin user made through the local shell, then a real key login."""
    own_key(monkeypatch, bed.host_key)
    phase = ssh_phase(tmp_path)
    wiz = FakeWizard()
    out = await step(phase, here_state(bed), wiz)
    rec = out.phases["ssh"]
    assert rec.status == "done", rec.message
    assert wiz.asked == [] and bed.password_tries == []
    assert stub_server_steps[1:] == ["admin_user"]
    assert rec.detail["initial_login"] == "local" and rec.detail["key_login"] is True
    assert bed.key_tries[-1] == "selfmcp"
    cfg = phase.settings.config(out)
    assert str(cfg.public_address) == "203.0.113.10" and cfg.host == "127.0.0.1"
    # a second run: the key works already, nothing is bootstrapped again
    stub_server_steps.clear()
    again = await step(ssh_phase(tmp_path), here_state(bed), FakeWizard())
    assert again.phases["ssh"].status == "done" and stub_server_steps == []


async def test_on_server_refuses_a_foreign_sshd(
        tmp_path: Path, bed: Bed, stub_server_steps: list[str],
        monkeypatch: pytest.MonkeyPatch) -> None:
    own_key(monkeypatch, asyncssh.generate_private_key("ssh-ed25519"))
    out = await step(ssh_phase(tmp_path), here_state(bed), FakeWizard())
    rec = out.phases["ssh"]
    assert rec.status == "failed" and "not this machine's own" in (rec.message or "")
    assert stub_server_steps == [] and bed.key_tries == []


async def test_on_server_preflight_names_this_server(tmp_path: Path) -> None:
    ctx = flow_ctx(tmp_path, kind="linux")
    state = new_state(host="127.0.0.1")
    state = state.touch(target=state.target.model_copy(update={
        "on_server": True, "public_ip": "203.0.113.10", "ssh_port": 1}))
    wiz = FakeWizard()
    await step(ps.PreflightPhase(ctx), state, wiz)
    assert "this computer: Linux (this server)" in wiz.lines
