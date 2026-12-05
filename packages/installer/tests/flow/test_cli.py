"""``selfmcp-install`` commands: start (cloud + local), status, resume, rollback-clients,
restore. The daemon is not spawned (a recording spawner); the host can be Windows."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner
from wizard_fakes import FakeRunner, mac_host, windows_host

from selfmcp_installer import cli
from selfmcp_installer.daemon import SelfmcpHome

pytestmark = pytest.mark.m5
runner = CliRunner()
PW = "server-" + "password-typed-once"


class Spawn:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, home: SelfmcpHome, *, password: Any = None,
                 extra_args: Any = ()) -> int:
        self.calls.append({"home": home, "password": password, "extra": list(extra_args)})
        return 4242


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    spawn = Spawn()
    box: dict[str, Any] = {"host": mac_host(tmp_path), "spawn": spawn, "tmp": tmp_path}
    monkeypatch.setattr(cli, "host_factory", lambda: box["host"])
    monkeypatch.setattr(cli, "spawner", spawn)
    return box


def home_of(env: dict[str, Any]) -> SelfmcpHome:
    return SelfmcpHome.of(env["host"])


def test_start_cloud_returns_fast_and_password_only_via_stdin(env: dict[str, Any]) -> None:
    t0 = time.monotonic()
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10", "--user", "root",
                                "--password-stdin"], input=PW + "\n")
    assert time.monotonic() - t0 < 5
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "RUNNING: preflight (1/13)"
    call = env["spawn"].calls[0]
    assert call["password"].get_secret_value() == PW
    assert PW not in " ".join(call["extra"])
    state = home_of(env).load()
    assert state is not None and state.target.host == "203.0.113.10"
    assert PW not in home_of(env).state_path.read_text()


@pytest.mark.parametrize("args", [[], ["--host", "203.0.113.10", "--local"],
                                  ["--host", "bad host!"]])
def test_start_refuses_bad_targets(env: dict[str, Any], args: list[str]) -> None:
    r = runner.invoke(cli.app, ["start", *args])
    assert r.exit_code == 1 and r.output.startswith("FAILED: preflight:")
    assert not env["spawn"].calls


def test_start_local(env: dict[str, Any]) -> None:
    r = runner.invoke(cli.app, ["start", "--local", "--local-port", "8780", "--no-browser"])
    assert r.exit_code == 0, r.output
    state = home_of(env).load()
    assert state is not None and state.target.mode == "local"
    assert state.target.local_port == 8780
    assert "--no-browser" in env["spawn"].calls[0]["extra"]


def test_start_again_resumes_the_same_install(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    first = home_of(env).load()
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    assert r.exit_code == 0
    again = home_of(env).load()
    assert first is not None and again is not None
    assert again.install_id == first.install_id and len(env["spawn"].calls) == 2


def test_start_other_host_refused_unless_new(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    r = runner.invoke(cli.app, ["start", "--host", "198.51.100.7"])
    assert r.exit_code == 1 and "unfinished install for 203.0.113.10" in r.output
    r = runner.invoke(cli.app, ["start", "--host", "198.51.100.7", "--new"])
    assert r.exit_code == 0
    kept = list(home_of(env).root.glob("install-state.*.json"))
    assert len(kept) == 1  # the old state is kept, never deleted


def test_start_when_daemon_running_prints_status(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    home_of(env).write_pid(os.getpid())
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    assert r.output.strip() == "RUNNING: preflight (1/13)"
    assert len(env["spawn"].calls) == 1


def test_start_on_windows_host_sets_acls(env: dict[str, Any]) -> None:
    fr = FakeRunner()
    env["host"] = windows_host(env["tmp"], fr)
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    assert r.exit_code == 0, r.output
    assert any(a[0] == "icacls" for a in fr.argvs())
    state = home_of(env).load()
    assert state is not None and state.os == "windows"


def test_start_in_a_sandbox_is_needs_user(env: dict[str, Any], tmp_path: Path) -> None:
    if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("POSIX modes")
    parent = tmp_path / "ro"
    parent.mkdir()
    parent.chmod(0o500)
    env["host"] = mac_host(parent)
    try:
        r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    finally:
        parent.chmod(0o700)
    assert r.exit_code == 0 and r.output.startswith("NEEDS_USER: the installer cannot write")


def test_status_lines(env: dict[str, Any]) -> None:
    r = runner.invoke(cli.app, ["status"])
    assert r.exit_code == 1 and "no install in progress" in r.output
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    r = runner.invoke(cli.app, ["status", "--wait", "0.05"])
    assert r.exit_code == 1 and "selfmcp-install resume" in r.output  # no daemon alive
    home_of(env).write_pid(os.getpid())
    r = runner.invoke(cli.app, ["status", "--wait", "0.05"])
    assert r.exit_code == 0 and r.output.strip() == "RUNNING: preflight (1/13)"


def test_resume_running_daemon_drops_requests(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    home = home_of(env)
    home.write_pid(os.getpid())
    r = runner.invoke(cli.app, ["resume"])
    assert r.exit_code == 0
    assert (home.control / "retry").exists() and (home.control / "reopen").exists()
    assert len(env["spawn"].calls) == 1


def test_resume_dead_daemon_respawns(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    r = runner.invoke(cli.app, ["resume", "--password-stdin"], input=PW + "\n")
    assert r.exit_code == 0 and len(env["spawn"].calls) == 2
    assert env["spawn"].calls[1]["password"].get_secret_value() == PW
    r = runner.invoke(cli.app, ["resume", "--home", str(env["tmp"] / "nowhere")])
    assert r.exit_code == 1


def test_start_with_settings_and_resume_reuses_the_launch(env: dict[str, Any]) -> None:
    """The source-checkout cloud path (ADR 0103): image archives + the connector profile
    come from a settings file; a resume after an interruption gets the same options."""
    tmp = env["tmp"]
    (tmp / "app.tar.gz").write_bytes(b"x")
    (tmp / "provision.yaml").write_text(
        "images:\n  app: {ref: 'selfmcp-app:vps', archive: app.tar.gz}\n"
        "connectors: true\nmem_limits: {app: 768}\n")
    key = tmp / "id_ed25519"
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10", "--ssh-key", str(key),
                                "--provision-settings", str(tmp / "provision.yaml"),
                                "--no-browser"])
    assert r.exit_code == 0, r.output
    first = env["spawn"].calls[0]["extra"]
    assert "--provision-settings" in first and str(key) in first and "--no-browser" in first
    r = runner.invoke(cli.app, ["resume"])
    assert r.exit_code == 0, r.output
    again = env["spawn"].calls[1]["extra"]
    assert again == [a for a in first if a != "--no-browser"]
    launch = home_of(env).launch_path.read_text()
    assert PW not in launch and "--reset-host-key" not in launch


@pytest.mark.parametrize("body", [
    "host: 198.51.100.1\n",                      # the target only from the command line
    "password: x\n",                             # never a password in a file
    "images:\n  app: {ref: 'x:y', archive: missing.tar.gz}\n",
    "[not, a, mapping]\n"])
def test_start_refuses_bad_settings(env: dict[str, Any], body: str) -> None:
    f = env["tmp"] / "bad.yaml"
    f.write_text(body)
    r = runner.invoke(cli.app, ["start", "--host", "203.0.113.10",
                                "--provision-settings", str(f)])
    assert r.exit_code == 1 and r.output.startswith("FAILED: preflight: provisioning"), \
        r.output
    assert not env["spawn"].calls


def test_rollback_clients_uses_the_clients_hook(env: dict[str, Any],
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_optional", lambda m, n: None)
    r = runner.invoke(cli.app, ["rollback-clients"])
    assert r.exit_code == 1 and "nothing was changed" in r.output  # no install here
    got: dict[str, Any] = {}

    def hook(root: Path, *, backup: str | None) -> list[str]:
        got["root"], got["backup"] = root, backup
        return ["a.json", "b.toml"]

    monkeypatch.setattr(cli, "_optional", lambda m, n: hook)
    r = runner.invoke(cli.app, ["rollback-clients", "--backup", "20261204T000000Z"])
    assert r.exit_code == 0 and "restored 2" in r.output
    assert got["backup"] == "20261204T000000Z"


class _Cmd:
    def __init__(self) -> None:
        self.ran: list[list[str]] = []

    def which(self, program: str) -> str | None:
        return None

    def run(self, argv: Any, *, timeout: float = 120.0) -> Any:
        from selfmcp_installer.clients.system import CommandResult

        self.ran.append(list(argv))
        return CommandResult(0)


class _Probe:
    def running(self, client: str) -> bool:
        return False


def test_rollback_clients_with_the_real_clients_package(env: dict[str, Any],
                                                        monkeypatch: pytest.MonkeyPatch
                                                        ) -> None:
    """No fake rollback: the CLI drives ``clients.rollback`` on a real config + backup.
    Without a server, the entry whose secret moved to the vault is reported, never
    written with a placeholder; the plain entry comes back and ``self`` goes."""
    import json

    from wizard_fakes import token_like

    from selfmcp_installer.clients import configs as C
    from selfmcp_installer.clients.backup import write_backup
    from selfmcp_installer.contracts.state import ClientRewrite

    cmd = _Cmd()
    monkeypatch.setattr(cli, "rollback_system", lambda: (cmd, _Probe()))
    runner.invoke(cli.app, ["start", "--local"])
    home = home_of(env)
    cfg = env["tmp"] / ".cursor" / "mcp.json"
    cfg.parent.mkdir()
    token = token_like()
    before = {"mcpServers": {
        "notes": {"command": "npx", "args": ["-y", "notes-mcp"]},
        "github": {"command": "gh-mcp", "env": {"GITHUB_TOKEN": token}},
        "local-only": {"command": "./tool"}}}
    cfg.write_text(json.dumps(before))
    cf = C.ConfigFile("cursor", cfg, "json", "cursor", "user")
    folder = home.root / "backups" / "20261204T000000Z"
    b = write_backup(folder, 1, cf, {token: "vault:item-1"}, "macos", cmd)
    assert token not in b.path.read_text()  # the redacted backup holds no secret
    full = b.path.with_name(b.path.stem + ".full.json")
    assert token in full.read_text()  # the full copy does (ADR 0103) ...
    full.unlink()  # ... first without it (an install before ADR 0103)
    cfg.write_text(json.dumps({"mcpServers": {"self": {"url": "http://127.0.0.1:8765/mcp"},
                                              "local-only": {"command": "./tool"}}}))
    st = home.load()
    assert st is not None
    home.save(st.touch(clients=(ClientRewrite(
        client="cursor", config_path=str(cfg), backup_dir=str(folder), self_added=True,
        login_done=True, verified=True,
        removed=("notes", "github"), kept=("local-only",)),)))

    r = runner.invoke(cli.app, ["rollback-clients"])
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    assert lines[0].startswith("NEEDS_USER: cursor/github") and "vault" in lines[0]
    assert "restored 1 entry" in r.output and "add that entry back by hand" in r.output
    after = json.loads(cfg.read_text())["mcpServers"]
    assert after["notes"] == before["mcpServers"]["notes"]
    assert "github" not in after and "local-only" in after
    assert "self" in after  # kept until every removed entry is back (clients/rollback)
    assert "«" not in cfg.read_text()  # no placeholder was written
    saved = home.load()
    assert saved is not None and saved.clients[0].removed == ("github",)
    r = runner.invoke(cli.app, ["rollback-clients"])  # a second run changes nothing else
    assert r.exit_code == 0 and json.loads(cfg.read_text())["mcpServers"] == after

    # with the full copy the entry comes back without the server
    cf.path.write_text(json.dumps(before))
    write_backup(folder, 1, cf, {token: "vault:item-1"}, "macos", cmd)
    cfg.write_text(json.dumps({"mcpServers": {**after}}))
    r = runner.invoke(cli.app, ["rollback-clients"])
    assert r.exit_code == 0, r.output
    assert json.loads(cfg.read_text())["mcpServers"] == before["mcpServers"], r.output

    r = runner.invoke(cli.app, ["rollback-clients", "--backup", "../elsewhere"])
    assert r.exit_code == 1 and "nothing was changed" in r.output


def test_rollback_refused_while_clients_phase_runs(env: dict[str, Any]) -> None:
    runner.invoke(cli.app, ["start", "--host", "203.0.113.10"])
    home = home_of(env)
    st = home.load()
    assert st is not None
    home.save(st.with_phase("clients", status="running"))
    home.write_pid(os.getpid())
    r = runner.invoke(cli.app, ["rollback-clients"])
    assert r.exit_code == 1 and "changing the AI apps right now" in r.output


def test_restore_refuses_without_a_source_or_unlock_secret(env: dict[str, Any]) -> None:
    r = runner.invoke(cli.app, ["restore", "--host", "203.0.113.10"])
    assert r.exit_code == 1 and "--from" in r.output
    r = runner.invoke(cli.app, ["restore", "--host", "203.0.113.10", "--from",
                                "s3:https://s3.example.org/b/selfmcp"],
                      input='{"restic_password": "x"}')
    assert r.exit_code == 1 and "Nothing was changed" in r.output


def test_version(env: dict[str, Any]) -> None:
    r = runner.invoke(cli.app, ["version"])
    assert r.exit_code == 0 and r.output.strip()
