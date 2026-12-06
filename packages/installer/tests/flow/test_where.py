"""The terminal step "Where should SelfMCP run?" (ADR 0107): each branch with typed
answers, flags that skip it, the no-terminal behaviour, and the on-server helpers. The
daemon is not spawned (a recording spawner); "this machine" facts are a fake."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import asyncssh
import pytest
from typer.testing import CliRunner
from wizard_fakes import mac_host, windows_host

from selfmcp_installer import cli, where
from selfmcp_installer.contracts.types import ON_SERVER_SKIPS
from selfmcp_installer.daemon import SelfmcpHome
from selfmcp_installer.provision import here
from selfmcp_installer.provision.here import HereFacts
from selfmcp_installer.testing.fakes import new_state
from selfmcp_installer.wizard.phases import LINK_FILE

pytestmark = pytest.mark.m5
runner = CliRunner()
PW = "typed-" + "server-password"
OWNER_PUB = asyncssh.generate_private_key("ssh-ed25519").export_public_key(
    "openssh").decode().strip()
LINUX_ROOT = HereFacts(linux=True, os_name="Ubuntu 24.04 LTS", root=True, docker=False,
                       public_ip="203.0.113.10", ssh_port=22, login_user="root",
                       owner_keys=1)


class Script:
    """A terminal that answers from a list, in order, and records what it printed."""

    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.out: list[str] = []
        self.secrets_asked = 0

    def _next(self, prompt: str) -> Any:
        self.out.append(f"? {prompt}")
        assert self.answers, f"no answer left for {prompt!r}; printed: {self.out}"
        got = self.answers.pop(0)
        if isinstance(got, BaseException):
            raise got
        return got

    def say(self, text: str = "") -> None:
        self.out.append(text)

    def ask(self, prompt: str, default: str | None = None) -> str:
        got = self._next(prompt)
        return default if got == "" and default is not None else str(got)

    def secret(self, prompt: str) -> str:
        self.secrets_asked += 1
        return str(self._next(prompt))

    def confirm(self, prompt: str, default: bool = True) -> bool:
        got = self._next(prompt)
        return default if got == "" else bool(got)

    @property
    def text(self) -> str:
        return "\n".join(self.out)


class Spawn:
    def __init__(self, link: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.link = link

    def __call__(self, home: SelfmcpHome, *, password: Any = None,
                 extra_args: Any = ()) -> int:
        self.calls.append({"home": home, "password": password, "extra": list(extra_args)})
        if self.link:  # the daemon writes the on-server window link
            home.root.mkdir(parents=True, exist_ok=True)
            (home.root / LINK_FILE).write_text(self.link + "\n")
        return 4242


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {"host": mac_host(tmp_path), "spawn": Spawn(), "tmp": tmp_path,
                           "tty": True, "facts": LINUX_ROOT, "keys": [], "terms": 0}
    monkeypatch.setattr(cli, "host_factory", lambda: box["host"])
    monkeypatch.setattr(cli, "spawner", lambda *a, **k: box["spawn"](*a, **k))
    monkeypatch.setattr(cli, "interactive", lambda: box["tty"])
    monkeypatch.setattr(cli, "here_facts", lambda pub: box["facts"])
    monkeypatch.setattr(cli, "add_owner_key", box["keys"].append)
    monkeypatch.setattr(cli, "LINK_WAIT", 0.2)

    def term() -> Script:
        box["terms"] += 1
        return box["script"]  # type: ignore[no-any-return]
    monkeypatch.setattr(cli, "terminal_factory", term)
    return box


def state_of(env: dict[str, Any]) -> Any:
    return SelfmcpHome.of(env["host"]).load()


def run(env: dict[str, Any], answers: list[Any], args: list[str] | None = None) -> Any:
    env["script"] = Script(answers)
    return runner.invoke(cli.app, args if args is not None else [])


# ------------------------------------------------------------------ (a) remote
def test_remote_with_password(env: dict[str, Any]) -> None:
    r = run(env, ["1", "not a host!", "203.0.113.10", "", "70000", "2222", "1", PW,
                  "Hub.Example.org.", True])
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "RUNNING: preflight (1/13)"
    t = env["script"].text
    assert "Step 1 of 3" in t and "Where should SelfMCP run?" in t
    assert "That is not an IP address" in t and "A port is a number" in t
    assert "SSH password (typed, not shown, never saved)" in t
    assert "server 203.0.113.10, user root, port 2222" in t
    assert "https://hub.example.org" in t
    assert PW not in t and env["script"].secrets_asked == 1
    call = env["spawn"].calls[0]
    assert call["password"].get_secret_value() == PW  # like --password-stdin
    assert PW not in " ".join(call["extra"])
    state = state_of(env)
    assert state.target.mode == "cloud" and not state.target.on_server
    assert (state.target.host, state.target.ssh_port) == ("203.0.113.10", 2222)
    assert state.phases["ssh"].detail["domain"] == "hub.example.org"
    assert PW not in SelfmcpHome.of(env["host"]).state_path.read_text()


def test_remote_with_a_key_from_dot_ssh(env: dict[str, Any]) -> None:
    ssh = env["tmp"] / ".ssh"
    ssh.mkdir()
    for name in ("id_ed25519", "work_rsa"):
        (ssh / name).write_text("private")
        (ssh / f"{name}.pub").write_text("public")
    (ssh / "orphan.pub").write_text("no private half")
    r = run(env, ["", "hub.example.org", "deploy", "", "2", "2", "", True])
    assert r.exit_code == 0, r.output
    t = env["script"].text
    assert "id_ed25519" in t and "work_rsa" in t and "orphan" not in t
    assert f"SSH key {ssh / 'work_rsa'}" in t and "free name" in t
    call = env["spawn"].calls[0]
    assert call["password"] is None and env["script"].secrets_asked == 0
    assert call["extra"][call["extra"].index("--ssh-key") + 1] == str(ssh / "work_rsa")
    state = state_of(env)
    assert state.target.ssh_user == "deploy" and state.target.host == "hub.example.org"
    assert "domain" not in state.phases["ssh"].detail


def test_remote_key_by_path_when_none_found(env: dict[str, Any]) -> None:
    key = env["tmp"] / "provider.key"
    key.write_text("private")
    r = run(env, ["1", "203.0.113.10", "", "", "2", str(env["tmp"] / "nope"), str(key), "",
                  True])
    assert r.exit_code == 0, r.output
    assert "No SSH keys found" in env["script"].text and "No such file" in env["script"].text
    extra = env["spawn"].calls[0]["extra"]
    assert extra[extra.index("--ssh-key") + 1] == str(key)


# ------------------------------------------------------------------ (b) here
def test_here_with_a_key_already_there(env: dict[str, Any]) -> None:
    env["spawn"] = Spawn(link="http://127.0.0.1:41234/one-time-token")
    r = run(env, ["2", "", "", True])
    assert r.exit_code == 0, r.output
    t = env["script"].text
    assert "running as root - ok" in t and "not installed yet" in t
    assert "Public IP address: 203.0.113.10" in t and "1 SSH key(s) found" in t
    assert "is not part of an install made on the server" in t
    assert "203-0-113-10.sslip.io" in t
    state = state_of(env)
    assert state.target.on_server and state.target.host == "127.0.0.1"
    assert state.target.public_ip == "203.0.113.10" and state.target.ssh_port == 22
    assert state.skipped_for_mode() == ON_SERVER_SKIPS
    assert env["keys"] == []
    assert "ssh -N -L 41234:127.0.0.1:41234 " in r.output
    assert "@203.0.113.10" in r.output
    assert "http://127.0.0.1:41234/one-time-token" in r.output


def test_here_without_a_key_asks_for_one_and_a_private_ip(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=True, root=True, docker=True, public_ip="10.0.0.5",
                             ssh_port=2200, login_user="root", owner_keys=0)
    r = run(env, ["2", "", "198.51.100.7", "not a key", "-----BEGIN OPENSSH PRIVATE KEY",
                  OWNER_PUB, "", True])
    assert r.exit_code == 0, r.output
    t = env["script"].text
    assert "address is private (10.0.0.5)" in t and "That is not an IP address" in t
    assert "has no SSH key" in t and "not an SSH public key" in t and "private key" in t
    assert env["keys"] == [OWNER_PUB]  # added only after the summary was confirmed
    state = state_of(env)
    assert state.target.public_ip == "198.51.100.7" and state.target.ssh_port == 2200


def test_here_on_a_laptop_goes_back_to_step_one(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=False)
    r = run(env, ["2", "3", True])
    assert r.exit_code == 0, r.output
    assert "Cannot install here: this computer is not a Linux server" in env["script"].text
    assert state_of(env).target.mode == "local"


def test_here_needs_root(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=True, root=False, sudo=False)
    r = run(env, ["2", "3", True])
    assert "needs root" in env["script"].text and r.exit_code == 0


# ------------------------------------------------------------------ (c) local, cancel
def test_local(env: dict[str, Any]) -> None:
    r = run(env, ["3", True], ["start"])
    assert r.exit_code == 0, r.output
    assert "only on this computer" in env["script"].text
    assert state_of(env).target.mode == "local"


def test_no_at_the_summary_then_change_the_answers(env: dict[str, Any]) -> None:
    r = run(env, ["3", False, True, "1", "203.0.113.10", "", "", "1", PW, "", True])
    assert r.exit_code == 0, r.output
    assert state_of(env).target.host == "203.0.113.10"


@pytest.mark.parametrize("answers", [["3", False, False], ["1", KeyboardInterrupt()]])
def test_cancel_changes_nothing(env: dict[str, Any], answers: list[Any]) -> None:
    script = Script(answers)
    if isinstance(answers[-1], KeyboardInterrupt):
        # what RichTerminal turns Ctrl+C into
        script.answers[-1] = where.Cancelled()
    env["script"] = script
    r = runner.invoke(cli.app, [])
    assert r.exit_code == 1 and "cancelled; nothing was changed" in r.output
    assert env["spawn"].calls == [] and state_of(env) is None


# ------------------------------------------------------------------ flags, no terminal
@pytest.mark.parametrize("args", [
    ["start", "--host", "203.0.113.10", "--user", "root"],
    ["start", "--local"],
])
def test_flags_skip_the_questions(env: dict[str, Any], args: list[str]) -> None:
    r = runner.invoke(cli.app, args)
    assert r.exit_code == 0, r.output
    assert env["terms"] == 0
    assert r.output.splitlines() == ["RUNNING: preflight (1/13)",
                                     "Next: selfmcp-install status --wait 480"]


def test_no_terminal_and_no_target_says_which_flags(env: dict[str, Any]) -> None:
    env["tty"] = False
    r = runner.invoke(cli.app, ["start"])
    assert r.exit_code == 1 and r.output.startswith("FAILED: preflight:")
    assert "--host" in r.output and "--here" in r.output and "--local" in r.output
    assert env["terms"] == 0 and env["spawn"].calls == []


def test_bare_command_without_terminal_prints_help(env: dict[str, Any]) -> None:
    env["tty"] = False
    r = runner.invoke(cli.app, [])
    assert r.exit_code == 2 and "start" in r.output and env["terms"] == 0


def test_two_targets_refused(env: dict[str, Any]) -> None:
    r = runner.invoke(cli.app, ["start", "--here", "--local"])
    assert r.exit_code == 1 and "only one of" in r.output


def test_here_flags(env: dict[str, Any]) -> None:
    env["spawn"] = Spawn(link="http://127.0.0.1:41000/tok")
    r = runner.invoke(cli.app, ["start", "--here", "--domain", "hub.example.org"])
    assert r.exit_code == 0, r.output
    assert env["terms"] == 0
    state = state_of(env)
    assert state.target.on_server and state.target.public_ip == "203.0.113.10"
    assert state.phases["ssh"].detail["domain"] == "hub.example.org"
    assert r.output.splitlines()[0] == "RUNNING: preflight (1/13)"


def test_here_flags_without_an_owner_key_refuse(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=True, root=True, public_ip="203.0.113.10",
                             owner_keys=0, login_user="root")
    r = runner.invoke(cli.app, ["start", "--here"])
    assert r.exit_code == 1 and "--owner-key" in r.output and env["spawn"].calls == []
    pub = env["tmp"] / "me.pub"
    pub.write_text(OWNER_PUB + "\n")
    r = runner.invoke(cli.app, ["start", "--here", "--owner-key", str(pub)])
    assert r.exit_code == 0, r.output
    assert env["keys"] == [OWNER_PUB]


def test_here_flags_with_a_private_ip_need_public_ip(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=True, root=True, public_ip="10.1.2.3", owner_keys=1)
    r = runner.invoke(cli.app, ["start", "--here"])
    assert r.exit_code == 1 and "--public-ip" in r.output
    r = runner.invoke(cli.app, ["start", "--here", "--public-ip", "198.51.100.7"])
    assert r.exit_code == 0, r.output
    assert state_of(env).target.public_ip == "198.51.100.7"


def test_here_on_a_laptop_refused(env: dict[str, Any]) -> None:
    env["facts"] = HereFacts(linux=False)
    r = runner.invoke(cli.app, ["start", "--here"])
    assert r.exit_code == 1 and "not a Linux server" in r.output


def test_windows_terminal_flow(env: dict[str, Any], tmp_path: Path) -> None:
    """The same questions on a Windows host (plain prompts, no Unix tty calls)."""
    env["host"] = windows_host(tmp_path)
    r = run(env, ["1", "203.0.113.10", "", "", "1", PW, "", True])
    assert r.exit_code == 0, r.output
    assert env["spawn"].calls[0]["password"].get_secret_value() == PW


def test_resume_on_server_prints_a_fresh_link(env: dict[str, Any]) -> None:
    env["spawn"] = Spawn(link="http://127.0.0.1:41500/first")
    assert runner.invoke(cli.app, ["start", "--here"]).exit_code == 0
    env["spawn"] = Spawn(link="http://127.0.0.1:41500/second")
    r = runner.invoke(cli.app, ["resume"])
    assert r.exit_code == 0, r.output
    assert "http://127.0.0.1:41500/second" in r.output


# ------------------------------------------------------------------ helpers
def test_on_server_state_rules() -> None:
    s = new_state(host="127.0.0.1")
    t = s.target.model_copy(update={"on_server": True, "public_ip": "203.0.113.10"})
    from selfmcp_installer.contracts.state import Target

    Target.model_validate(t.model_dump())
    with pytest.raises(ValueError):
        Target(mode="cloud", host="127.0.0.1", on_server=True)  # no public IP
    with pytest.raises(ValueError):
        Target(mode="cloud", host="127.0.0.1", on_server=True, public_ip="not-an-ip")


def test_summary_on_server_says_nothing_moved(tmp_path: Path) -> None:
    from selfmcp_installer.summary import summary_lines

    s = new_state(host="127.0.0.1")
    s = s.touch(target=s.target.model_copy(update={
        "on_server": True, "public_ip": "203.0.113.10",
        "canonical_url": "https://203-0-113-10.sslip.io/mcp"}))
    text = "\n".join(summary_lines(s, tmp_path))
    assert "Nothing was moved" in text
    assert "selfmcp-install start --host 203.0.113.10 --ssh-key" in text
    assert "rollback-clients" not in text


def test_owner_keys_and_adding_one(tmp_path: Path) -> None:
    installer = asyncssh.generate_private_key("ssh-ed25519").export_public_key(
        "openssh").decode().strip()
    assert here.owner_keys(tmp_path) == 0
    ak = here.add_owner_key(installer, user="nobody-here", home=tmp_path)
    assert here.owner_keys(tmp_path, installer) == 0  # the installer's key does not count
    here.add_owner_key(OWNER_PUB, user="nobody-here", home=tmp_path)
    here.add_owner_key(OWNER_PUB, user="nobody-here", home=tmp_path)  # once only
    assert here.owner_keys(tmp_path, installer) == 1
    assert ak.read_text().count(OWNER_PUB.split()[1]) == 1
    if os.name != "nt":
        assert ak.stat().st_mode & 0o777 == 0o600


def test_check_public_key() -> None:
    assert here.check_public_key("  " + OWNER_PUB + "\n") == OWNER_PUB
    for bad in ("", "ssh-ed25519 AAAA", "-----BEGIN OPENSSH PRIVATE KEY-----"):
        with pytest.raises(ValueError):
            here.check_public_key(bad)


def test_sshd_port_and_ip_helpers() -> None:
    class Got:
        stdout = "port 2200\nport 22\naddressfamily any\n"

    assert here.sshd_port(lambda *a, **k: Got()) == 2200
    assert here.sshd_port(lambda *a, **k: (_ for _ in ()).throw(OSError())) == 22
    assert here.is_private("10.0.0.1") and here.is_private("100.64.1.1")
    assert not here.is_private("203.0.113.10") and here.is_private("fd00::1")
    assert not here.is_private("8.8.8.8")
    assert where.sslip_name("203.0.113.10") == "203-0-113-10.sslip.io"
    assert where.sslip_name("2001:db8::1") is None


async def test_local_shell_runs_commands() -> None:
    if os.name == "nt":
        pytest.skip("POSIX shell")
    sh = here.LocalShell(root=True)  # no sudo in a unit test
    got = await sh.run("printf hi; printf oops >&2")
    assert (got.stdout, got.stderr, got.ok) == ("hi", "oops", True)
    fed = await sh.run("cat", input=b"data")
    assert fed.stdout == "data"
    from selfmcp_installer.ssh import CommandFailed

    with pytest.raises(CommandFailed):
        await sh.run("exit 3")
    slow = await sh.run("sleep 5", check=False, time_limit=0.2)
    assert slow.exit_status == 124


def test_facts_problem_texts() -> None:
    assert HereFacts(linux=True, root=True).problem() is None
    assert HereFacts(linux=True, sudo=True).problem() is None
    assert "not a Linux server" in (HereFacts(linux=False).problem() or "")
    assert "needs root" in (HereFacts(linux=True).problem() or "")


def test_unfinished_install_is_named_before_any_question(env: dict[str, Any]) -> None:
    assert runner.invoke(cli.app, ["start", "--host", "203.0.113.10"]).exit_code == 0
    r = run(env, [])  # no answers: nothing may be asked
    assert r.exit_code == 1 and "unfinished install for 203.0.113.10" in r.output
    assert env["terms"] == 0 and len(env["spawn"].calls) == 1
