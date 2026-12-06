"""``selfmcp-install`` (ARCH §13.1). The installing agent runs ``start`` once, then loops
``status --wait 480`` until ``DONE`` or ``NEEDS_USER: <instruction>`` and relays the
instruction verbatim. Nothing reads stdin after ``start``; a password comes only through
``--password-stdin``, never as an argument.

Every command prints exactly one status line first (``DONE``, ``NEEDS_USER: ...``,
``RUNNING: <phase> (<n>/13)``, ``FAILED: <phase>: <reason>``). Exit codes: 0 for DONE,
RUNNING and NEEDS_USER; 1 for FAILED; 2 for a command not available yet.

A person in a terminal may run ``selfmcp-install`` (or ``start``) without a target: it
then asks where to install (``where.py``, ADR 0107) and starts the same install the flags
would. Without a terminal, ``start`` needs one of ``--host``, ``--here`` or ``--local``.
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import SecretStr

from selfmcp_installer.clients.rollback import RollbackReport
from selfmcp_installer.clients.rollback import rollback_clients as run_rollback
from selfmcp_installer.clients.system import (
    CommandRunner,
    ProcessProbe,
    PsutilProbe,
    SubprocessRunner,
)
from selfmcp_installer.contracts.phase import NeedsUser, reopen_problems, status_line
from selfmcp_installer.contracts.state import InstallState, StateError, Target
from selfmcp_installer.daemon import (
    REOPEN,
    RETRY,
    Host,
    SelfmcpHome,
    installer_version,
    read_status,
    spawn_daemon,
    wait_status,
)
from selfmcp_installer.device.hub import HubError, OwnerSession
from selfmcp_installer.progress import ProblemLog

app = typer.Typer(name="selfmcp-install", add_completion=False,
                  invoke_without_command=True)

# Seams for tests (a Windows host on any OS, a fake spawner, a scripted terminal, the
# facts of "this machine as the server").
host_factory: Callable[[], Host] = Host.current
spawner: Callable[..., int] = spawn_daemon


def _is_tty() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


interactive: Callable[[], bool] = _is_tty
terminal_factory: Callable[[], Any] = lambda: _rich_terminal()  # noqa: E731
here_facts: Callable[[str | None], Any] = lambda pub: _gather(pub)  # noqa: E731
add_owner_key: Callable[[str], Any] = lambda line: _add_key(line)  # noqa: E731
LINK_WAIT = 20.0  # seconds `start`/`resume` wait for the on-server window link


def _rich_terminal() -> Any:
    from selfmcp_installer.where import RichTerminal

    return RichTerminal()


def _gather(pub: str | None) -> Any:
    from selfmcp_installer.provision.here import gather

    return gather(pub)


def _add_key(line: str) -> Any:
    from selfmcp_installer.provision.here import add_owner_key as add

    return add(line)


NO_TARGET = ("FAILED: preflight: say where to install: --host <server address> (a server "
             "over SSH), --here (run on the server itself) or --local (this computer); or "
             "run selfmcp-install in a terminal to choose")


@app.callback()
def _root(ctx: typer.Context) -> None:
    """SelfMCP installer. Run it without a command in a terminal to be asked where to
    install; agents use `start --host ...` and `status --wait 480`."""
    if ctx.invoked_subcommand is not None:
        return
    if not interactive():
        typer.echo(ctx.get_help())
        raise typer.Exit(2)
    start()

HomeOpt = Annotated[Path | None, typer.Option("--home", hidden=True,
                                              help="Installer folder (tests)")]


def _home(home: Path | None) -> SelfmcpHome:
    return SelfmcpHome.of(host_factory(), home)


def _say(line: str) -> None:
    typer.echo(line)
    if line.startswith("FAILED:"):
        raise typer.Exit(1)


def _read_password(flag: bool) -> SecretStr | None:
    if not flag:
        return None
    line = sys.stdin.readline().rstrip("\r\n")
    return SecretStr(line) if line else None


def _valid_host(value: str) -> bool:
    from selfmcp_installer.provision.config import is_hostname

    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return is_hostname(value)


def _image_ok(*images: str | None) -> None:
    from selfmcp_installer.provision.config import IMAGE_RE

    for image in images:
        if image and not IMAGE_RE.match(image):
            _say(f"FAILED: preflight: {image!r} is not an image reference")


def _ensure(home: SelfmcpHome) -> list[str] | None:
    try:
        return home.ensure()
    except NeedsUser as e:
        typer.echo(f"NEEDS_USER: {e}")
        return None


# Keys a --provision-settings file may set (images and the server profile); the target,
# key and paths always come from the command line and the installer itself.
SETTINGS_KEYS = frozenset({"images", "connectors", "mem_limits", "healthz_timeout",
                           "tls_timeout", "app_env", "updater_feed", "release_feed",
                           "release_channel", "release_key"})


def _settings_ok(path: Path | None) -> Path | None:
    """Check a --provision-settings file before the daemon starts; returns it absolute."""
    if path is None:
        return None
    from selfmcp_installer.provision.config import ConfigError, ImageSpec, load_settings

    path = path.expanduser().resolve()
    try:
        raw = load_settings(path)
        extra = sorted(set(raw) - SETTINGS_KEYS)
        if extra:
            raise ConfigError(f"{path.name} may only set {', '.join(sorted(SETTINGS_KEYS))}"
                              f" (found {', '.join(extra)})")
        for spec in (raw.get("images") or {}).values():
            ImageSpec.model_validate(spec)
    except (ConfigError, ValueError) as e:
        _say(f"FAILED: preflight: provisioning settings: {str(e).splitlines()[0][:300]}")
    return path


def _extra_args(ssh_key: Path | None, reset_host_key: bool, bundle_dir: Path | None,
                app_image: str | None, no_browser: bool,
                vaultd_image: str | None = None,
                settings: Path | None = None, release_feed: str | None = None,
                release_channel: str | None = None) -> list[str]:
    out: list[str] = []
    if release_feed is not None:
        out += ["--release-feed", release_feed]
    if release_channel:
        out += ["--release-channel", release_channel]
    if ssh_key is not None:
        out += ["--ssh-key", str(ssh_key.expanduser().resolve())]
    if settings is not None:
        out += ["--provision-settings", str(settings)]
    if reset_host_key:
        out.append("--reset-host-key")
    if bundle_dir is not None:
        out += ["--bundle-dir", str(bundle_dir)]
    if app_image:
        out += ["--app-image", app_image]
    if vaultd_image:
        out += ["--vaultd-image", vaultd_image]
    if no_browser:
        out.append("--no-browser")
    return out


def _valid_domain(value: str) -> bool:
    from selfmcp_installer.provision.config import is_hostname

    return "." in value and is_hostname(value)


def _unfinished(h: SelfmcpHome) -> bool:
    """Before asking anything: an install already running or unfinished is resumed, not
    asked about again (the same answers ``start`` gives later)."""
    if h.daemon_alive():
        _say(read_status(h))
        return True
    try:
        existing = h.load()
    except StateError:
        return False  # `start` reports it after the questions with its own advice
    if existing is None or existing.done:
        return False
    where = existing.target.host if existing.target.mode == "cloud" else "this computer"
    if existing.target.on_server:
        where = "this server"
    _say(f"FAILED: preflight: an unfinished install for {where} exists; run "
         "selfmcp-install resume, or start --new to begin again (the old state is kept)")
    return True


def _ask_where() -> Any:
    """The terminal step "Where should SelfMCP run?" (``where.py``); None if cancelled."""
    from selfmcp_installer.where import Cancelled, Env, ask_where

    h = host_factory()
    env = Env(home=h.home(), here_facts=lambda: here_facts(_installer_pub()),
              valid_host=_valid_host, valid_domain=_valid_domain)
    try:
        return ask_where(terminal_factory(), env)
    except Cancelled:
        _say("FAILED: preflight: cancelled; nothing was changed")
        return None


def _installer_pub() -> str | None:
    from selfmcp_installer.ssh.keys import default_key_path

    try:
        pub = default_key_path(host_factory().home()).with_suffix(".pub")
        return pub.read_text("utf-8") if pub.is_file() else None
    except (OSError, NeedsUser):
        return None


def _owner_key_line(value: str) -> str:
    from selfmcp_installer.provision.here import check_public_key

    path = Path(value).expanduser()
    if not value.lstrip().startswith(("ssh-", "ecdsa-", "sk-")) and path.is_file():
        value = path.read_text("utf-8").strip().splitlines()[0] if path.stat().st_size \
            else ""
    return check_public_key(value)


def _here_target(port: int | None, public_ip: str | None, owner_key: str | None
                 ) -> tuple[str, int, str, str | None]:
    """``--here``: this machine must be a Linux server we are root on, with a public IP
    and an SSH key its owner logs in with (password SSH goes off). Nothing changes yet.
    Returns (ssh host, ssh port, public IP, owner key to add)."""
    from selfmcp_installer.provision.here import LOOPBACK, is_private

    facts = here_facts(_installer_pub())
    problem = facts.problem()
    if problem is not None:
        _say(f"FAILED: preflight: {problem}")
    if public_ip:
        try:
            ipaddress.ip_address(public_ip)
        except ValueError:
            _say(f"FAILED: preflight: {public_ip!r} is not an IP address")
    elif facts.public_ip and not is_private(facts.public_ip):
        public_ip = facts.public_ip
    else:
        _say("FAILED: preflight: this server's own address is private"
             f"{f' ({facts.public_ip})' if facts.public_ip else ''}; give its public IP "
             "with --public-ip <address> (from your provider's panel)")
    if owner_key:
        try:
            owner_key = _owner_key_line(owner_key)
        except (OSError, ValueError) as e:
            _say(f"FAILED: preflight: --owner-key: {e}")
    elif not facts.owner_keys:
        _say(f"FAILED: preflight: your SSH login ({facts.login_user}) has no SSH key, and "
             "the install switches password login off; add your public key with "
             "--owner-key \"ssh-ed25519 AAAA...\" (or a .pub file)")
    assert public_ip is not None
    return LOOPBACK, port or facts.ssh_port, public_ip, owner_key


def _print_link(h: SelfmcpHome, state: InstallState, since: float) -> None:
    """On the server itself (ADR 0107): print how to open the installer window from the
    owner's computer through an SSH tunnel. The link is one-time and owner-only on disk;
    it is printed to this terminal only, never to the status line or the log."""
    from selfmcp_installer.provision.here import login_user
    from selfmcp_installer.wizard.phases import LINK_FILE

    path = h.root / LINK_FILE
    deadline = time.monotonic() + LINK_WAIT
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_mtime >= since - 1:
            break
        time.sleep(0.25)
    if not path.exists():
        typer.echo("The installer window is not ready yet; run selfmcp-install resume in a "
                   "minute to get its link.")
        return
    url = path.read_text("utf-8").strip()
    wport = url.split("//", 1)[-1].split("/", 1)[0].rsplit(":", 1)[-1]
    t = state.target
    sport = "" if t.ssh_port == 22 else f" -p {t.ssh_port}"
    typer.echo("")
    typer.echo("Open the installer window from your own computer (this server has no "
               "browser):")
    typer.echo("  1. On your computer, in a terminal, run this and leave it open:")
    typer.echo(f"       ssh -N -L {wport}:127.0.0.1:{wport}{sport} "
               f"{login_user()}@{t.public_ip}")
    typer.echo("  2. In your computer's browser, open:")
    typer.echo(f"       {url}")
    typer.echo("  The link works once. A new one: selfmcp-install resume (on this server).")


@app.command()
def start(
    host: Annotated[str | None, typer.Option(help="Server IP address or host name")] = None,
    user: Annotated[str, typer.Option(help="SSH user that may use sudo")] = "root",
    port: Annotated[int | None, typer.Option(
        help="SSH port (default 22; with --here: the port this server's sshd uses)")] = None,
    password_stdin: Annotated[bool, typer.Option(
        "--password-stdin", help="Read the SSH password from stdin (one line)")] = False,
    ssh_key: Annotated[Path | None, typer.Option(help="Use this SSH key instead of a "
                                                  "password")] = None,
    reset_host_key: Annotated[bool, typer.Option(
        help="Accept a changed server key (only after you reinstalled the server)")] = False,
    local: Annotated[bool, typer.Option("--local", help="Install on this computer with "
                                         "Docker Desktop instead of a server")] = False,
    here: Annotated[bool, typer.Option(
        "--here", help="Install on this machine as the server (run the installer on the "
                       "VPS itself; no SSH from another computer)")] = False,
    public_ip: Annotated[str | None, typer.Option(
        help="With --here: this server's public IP (default: detected)")] = None,
    owner_key: Annotated[str | None, typer.Option(
        help="With --here: your SSH public key (a line or a .pub file) to add before "
             "password login is switched off; needed when your login has no key")] = None,
    domain: Annotated[str | None, typer.Option(
        help="Your own domain whose A record points to the server (default: a free "
             "sslip.io name)")] = None,
    local_port: Annotated[int | None, typer.Option(help="Port on 127.0.0.1 (local "
                                                    "mode)")] = None,
    new: Annotated[bool, typer.Option("--new", help="Begin a new install; the old state "
                                      "file is kept under a dated name")] = False,
    home: HomeOpt = None,
    bundle_dir: Annotated[Path | None, typer.Option(hidden=True)] = None,
    app_image: Annotated[str | None, typer.Option(
        help="SelfMCP app image instead of the release's (source checkout)")] = None,
    vaultd_image: Annotated[str | None, typer.Option(
        help="SelfMCP vault image, local mode (needed until a release pins one)")] = None,
    provision_settings: Annotated[Path | None, typer.Option(
        "--provision-settings", help="YAML with image archives and the server profile "
        "(made by `make vps-install` from a source checkout)")] = None,
    release_feed: Annotated[str | None, typer.Option(
        help="Signed release feed the server's images come from (default: the "
             "project's feed; '' = none, give images instead)")] = None,
    release_channel: Annotated[str | None, typer.Option(
        help="Release channel: alpha (default during the beta) or stable")] = None,
    no_browser: Annotated[bool, typer.Option(hidden=True)] = False,
) -> None:
    """Start the install in the background and open the installer window. In a
    terminal and without --host/--here/--local, it first asks where to install."""
    password = _read_password(password_stdin)
    settings = _settings_ok(provision_settings)
    chosen = sum((bool(host), local, here))
    if chosen > 1:
        _say("FAILED: preflight: give only one of --host <server address>, --here or "
             "--local")
    if chosen == 0:
        if not interactive():
            _say(NO_TARGET)
        if not new and _unfinished(_home(home)):
            return
        plan = _ask_where()
        if plan is None:
            return
        host, user, port, domain = plan.host, plan.user, plan.port, plan.domain
        local, here = plan.mode == "local", plan.mode == "here"
        public_ip, owner_key = plan.public_ip, plan.owner_key
        if plan.password is not None:
            password = plan.password
        if plan.ssh_key is not None:
            ssh_key = plan.ssh_key
    if domain is not None:
        domain = domain.strip().lower().rstrip(".") or None
        if domain is not None and not _valid_domain(domain):
            _say(f"FAILED: preflight: {domain!r} is not a domain name")
    on_server = _here_target(port, public_ip, owner_key) if here else None
    if on_server is not None:
        host, port, public_ip, owner_key = on_server
    port = 22 if port is None else port
    if host and not _valid_host(host):
        _say(f"FAILED: preflight: {host!r} is not an IP address or host name")
    if not 1 <= port <= 65535 or (local_port is not None and not 1 <= local_port <= 65535):
        _say("FAILED: preflight: port out of range")
    _image_ok(app_image, vaultd_image)
    if release_channel not in (None, "alpha", "stable"):
        _say("FAILED: preflight: --release-channel is alpha or stable")
    if release_feed and not release_feed.startswith(("oci://", "https://", "file://")):
        _say("FAILED: preflight: --release-feed is an oci://, https:// or file:// URL")
    h = _home(home)
    warnings = _ensure(h)
    if warnings is None:
        return
    if h.daemon_alive():
        _say(read_status(h))
        return
    target = Target(mode="local", local_port=local_port) if local else Target(
        mode="cloud", host=host, ssh_user=user, ssh_port=port, on_server=here,
        public_ip=public_ip if here else None)
    try:
        existing = h.load()
    except StateError as e:
        _say(f"FAILED: preflight: {e}; run start --new to begin again (the old file is "
             "kept)")
        return
    if existing is not None and new:
        h.archive_state()
        existing = None
    if existing is not None and _same_target(existing.target, target):
        if existing.done:
            _say("DONE")
            return
        state = existing
    elif existing is not None:
        where = existing.target.host or "this computer"
        _say(f"FAILED: preflight: an unfinished install for {where} exists; run "
             "selfmcp-install resume, or start --new to begin again (the old state is "
             "kept)")
        return
    else:
        state = InstallState(installer_version=installer_version(),
                             os=h.host.os_name, target=target)
    if domain and state.phases["ssh"].status not in ("done", "skipped"):
        state = state.with_phase("ssh", detail={**state.phases["ssh"].detail,
                                                "domain": domain})
    if owner_key:
        try:
            add_owner_key(owner_key)
        except OSError as e:
            _say(f"FAILED: preflight: could not add your SSH key ({e}); nothing was "
                 "changed")
    h.save(state)
    for w in warnings:
        h.log(f"warning: {w}")
    args = _extra_args(ssh_key, False, bundle_dir, app_image, False, vaultd_image,
                       settings, release_feed, release_channel)
    h.save_launch(args)
    t0 = time.time()
    spawner(h, password=password,
            extra_args=[*args, *(["--reset-host-key"] if reset_host_key else []),
                        *(["--no-browser"] if no_browser else [])])
    password = None
    typer.echo(status_line(state))
    typer.echo("Next: selfmcp-install status --wait 480")
    if state.target.on_server:
        _print_link(h, state, t0)


def _same_target(a: Target, b: Target) -> bool:
    if a.mode != b.mode or a.on_server != b.on_server:
        return False
    return a.mode == "local" or (a.host == b.host and a.ssh_user == b.ssh_user)


@app.command()
def status(
    wait: Annotated[float, typer.Option(help="Wait up to this many seconds for DONE, "
                                        "NEEDS_USER or FAILED")] = 0,
    home: HomeOpt = None,
) -> None:
    """Print one status line."""
    h = _home(home)
    line = asyncio.run(wait_status(h, wait)) if wait > 0 else read_status(h)
    _say(line)


@app.command()
def resume(
    password_stdin: Annotated[bool, typer.Option(
        "--password-stdin", help="Read the SSH password from stdin (one line)")] = False,
    home: HomeOpt = None,
    bundle_dir: Annotated[Path | None, typer.Option(hidden=True)] = None,
    app_image: Annotated[str | None, typer.Option(
        help="SelfMCP app image instead of the release's (source checkout)")] = None,
    vaultd_image: Annotated[str | None, typer.Option(
        help="SelfMCP vault image, local mode (needed until a release pins one)")] = None,
    no_browser: Annotated[bool, typer.Option(hidden=True)] = False,
    retry_problems: Annotated[bool, typer.Option(
        "--retry-problems", help="Run again every step that listed something that did "
        "not work (files not uploaded, AI apps not signed in, skipped steps)")] = False,
) -> None:
    """Continue after NEEDS_USER, a stop or a restart; reopens the installer window."""
    password = _read_password(password_stdin)
    _image_ok(app_image, vaultd_image)
    h = _home(home)
    if _ensure(h) is None:
        return
    try:
        state = h.load()
    except StateError as e:
        _say(f"FAILED: preflight: {e}")
        return
    if state is None:
        _say("FAILED: preflight: no install in progress; run: selfmcp-install start")
        return
    was_done = state.done
    if retry_problems:
        if h.daemon_alive() and not was_done:
            _say(read_status(h))
            typer.echo("The installer is still running; run this again when it is done.")
            return
        state, again = reopen_problems(state)
        if again:
            ProblemLog(h.root, str(state.install_id)).archive()
            h.save(state)
            typer.echo("Running again: " + ", ".join(again))
        else:
            typer.echo("Nothing to run again: no step listed a problem.")
    if state.done:
        _say("DONE")
        return
    t0 = time.time()
    if h.daemon_alive() and not was_done:
        h.request(REOPEN)
        h.request(RETRY)
        _say(read_status(h))
        if state.target.on_server:
            _print_link(h, state, t0)
        return
    given = _extra_args(None, False, bundle_dir, app_image, False, vaultd_image)
    # the options `start` was given (images, key, settings) unless overridden here
    args = given or h.launch_args()
    spawner(h, password=password,
            extra_args=[*args, *(["--no-browser"] if no_browser else [])])
    typer.echo(status_line(state))
    if state.target.on_server:
        _print_link(h, state, t0)


@app.command("rollback-clients")
def rollback_clients(
    backup: Annotated[str | None, typer.Option(help="Backup folder name under "
                                               "~/.selfmcp/backups (default: the one the "
                                               "install recorded)")] = None,
    home: HomeOpt = None,
) -> None:
    """Put the AI apps' config files back as they were before the install."""
    h = _home(home)
    try:
        state = h.load()
    except StateError as e:
        _say(f"FAILED: clients: {e}; nothing was changed")
        return
    if (h.daemon_alive() and state is not None
            and state.phases["clients"].status in ("running", "needs_user")):
        _say("FAILED: clients: the installer is changing the AI apps right now; wait until "
             "it stops, then run rollback-clients")
        return
    try:
        _rollback_apps(h, state, backup)
    finally:  # CLAUDE.md / AGENTS.md rewritten by "Make SelfMCP your AI's memory"
        from selfmcp_installer.clients.instructions import restore_all

        for line in restore_all(h.root):
            typer.echo(line)


def _rollback_apps(h: SelfmcpHome, state: InstallState | None, backup: str | None) -> None:
    fn = _optional("selfmcp_installer.clients.rollback", "cli_rollback")
    if fn is not None:  # WS-Migrate's own entry point, when it provides one
        restored: Sequence[str] = fn(h.root, backup=backup)
        typer.echo(f"DONE: restored {len(restored)} config file(s)")
        return
    if state is None:
        _say("FAILED: clients: no install on this computer; nothing was changed")
        return
    if backup is not None:
        folder = h.root / "backups" / backup
        if Path(backup).name != backup or backup in (".", "..") or not folder.is_dir():
            _say(f"FAILED: clients: no backup folder {backup!r} in {h.root / 'backups'}; "
                 "nothing was changed")
            return
        state = state.touch(clients=tuple(
            r.model_copy(update={"backup_dir": str(folder)}) for r in state.clients))
    if not any(r.backup_dir for r in state.clients):
        typer.echo("DONE: the installer changed no AI app on this computer")
        return
    new, report = asyncio.run(offline_rollback(state))
    h.save(new)
    n = sum(len(v) for v in report.restored.values())
    head = f"restored {n} entr{'y' if n == 1 else 'ies'}, removed self from " \
           f"{len(report.self_removed)} app(s)"
    if report.ok:
        typer.echo(f"DONE: {head}")
        return
    typer.echo(f"NEEDS_USER: {report.problems[0]}")
    for line in (head, *report.problems[1:]):
        typer.echo(line)
    if any("from the vault" in p for p in report.problems):
        typer.echo(VAULT_HINT)


VAULT_HINT = ("This command does not sign in to your server, so it cannot read secrets that "
              "moved to your vault: open the vault in your SelfMCP panel, copy the value "
              "and add that entry back by hand (the other entries are back already).")


def rollback_system() -> tuple[CommandRunner, ProcessProbe]:
    """The command runner and process probe the rollback uses (a seam for tests)."""
    return SubprocessRunner(), PsutilProbe()


class NoServerHub:
    """``HubApi`` without a server: every call fails with a plain reason, so
    ``rollback_clients`` reports the entries that need a vault value."""

    REASON = "rollback-clients runs without your server"

    async def register_device(self, owner: OwnerSession, **_: Any) -> Any:
        raise HubError(self.REASON)

    async def issue_token(self, owner: OwnerSession, **_: Any) -> Any:
        raise HubError(self.REASON)

    async def put_secret(self, owner: OwnerSession, **_: Any) -> str:
        raise HubError(self.REASON)

    async def read_secret(self, owner: OwnerSession, ref: str) -> SecretStr:
        raise HubError(self.REASON)

    async def create_draft(self, owner: OwnerSession, **_: Any) -> str:
        raise HubError(self.REASON)

    async def connections(self, owner: OwnerSession) -> Sequence[Any]:
        raise HubError(self.REASON)


async def offline_rollback(state: InstallState) -> tuple[InstallState, RollbackReport]:
    """``clients.rollback.rollback_clients`` without a server session: every entry that
    needs no vault value comes back and ``self`` is removed; an entry whose secret moved
    to the vault is reported ("restore this entry by hand"), never written with a
    placeholder."""
    runner, probe = rollback_system()
    no_session = OwnerSession(session_id="none", authenticated_at=datetime.now(UTC),
                              factor="totp")
    return await run_rollback(state, hub=NoServerHub(),  # type: ignore[arg-type]
                              owner=no_session, runner=runner, probe=probe)


@app.command()
def restore(
    host: Annotated[str | None, typer.Option(help="New server address")] = None,
    source: Annotated[str | None, typer.Option(
        "--from", help="The backup's restic repository, e.g. s3:https://<endpoint>/<bucket>/"
                       "selfmcp")] = None,
    user: Annotated[str, typer.Option(help="SSH user that may use sudo")] = "root",
    port: Annotated[int, typer.Option(help="SSH port")] = 22,
    ssh_key: Annotated[Path | None, typer.Option(help="Installer SSH key")] = None,
    app_image: Annotated[str | None, typer.Option(help="SelfMCP app image")] = None,
    backup_image: Annotated[str, typer.Option(help="Backup runner image")
                            ] = "selfmcp-backup:dev",
    backup_archive: Annotated[Path | None, typer.Option(
        help="`docker save` archive of the backup runner image")] = None,
    snapshot: Annotated[str, typer.Option(help="Snapshot id")] = "latest",
    cacert: Annotated[Path | None, typer.Option(
        help="CA file of an S3 endpoint with a private CA")] = None,
    settings_file: Annotated[Path | None, typer.Option(
        "--provision-settings", hidden=True, help="Extra provisioning settings (JSON)")
                             ] = None,
    home: HomeOpt = None,
) -> None:
    """Restore a server from a backup onto a fresh server.

    Reads one JSON object on stdin: ``{"settings": {...key ids...}, "secrets": {...},
    "restic_password": "...", "password": "<vault password>"}`` (or
    ``"recovery_phrase"`` instead of ``"password"``)."""
    import json

    from selfmcp_core.contracts.backups import TargetError
    from selfmcp_installer.provision.phase_set import DEPLOY_DIR, repo_bundle
    from selfmcp_installer.restore.flow import RestoreFailed, RestoreRequest, plan_from_answers
    from selfmcp_installer.restore.run import restore_host
    from selfmcp_installer.ssh.keys import default_key_path

    if not host or not source:
        _say("FAILED: restore: give --host <new server> and --from <backup repository>")
        return
    if not _valid_host(host):
        _say(f"FAILED: restore: {host!r} is not an IP address or host name")
    _image_ok(app_image, backup_image)
    try:
        answers = json.loads(sys.stdin.read(64 * 1024) or "{}")
        plan = plan_from_answers(source, answers.get("settings") or {},
                                 answers.get("secrets") or {},
                                 str(answers.get("restic_password") or ""))
        unlock = {k: str(answers[k]) for k in ("password", "recovery_phrase")
                  if answers.get(k)}
        req = RestoreRequest(plan=plan, unlock=unlock, backup_image=backup_image,
                             backup_archive=backup_archive, snapshot=snapshot,
                             cacert=cacert)
        req.check()
    except (ValueError, TargetError) as e:
        _say(f"FAILED: restore: {e}. Nothing was changed")
        return
    h = _home(home)
    data: dict[str, Any] = {
        "host": host, "port": port, "user": user,
        "key_path": ssh_key or default_key_path(h.host.home()),
        "known_hosts_path": h.root / "known_hosts", "bundle_dir": repo_bundle(),
        "deploy_dir": DEPLOY_DIR}
    if app_image:
        data["images"] = {"app": {"ref": app_image}}
    if settings_file is not None:
        data.update(json.loads(settings_file.read_text()))
    from selfmcp_core.scrub import default_scrubber
    from selfmcp_installer.provision.config import ProvisionConfig

    for v in (*unlock.values(), plan["restic_password"], *plan["secrets"].values()):
        default_scrubber.add_secret(str(v))
    try:
        cfg = ProvisionConfig.model_validate(data)
        report = asyncio.run(restore_host(cfg, req, log=typer.echo))
    except RestoreFailed as e:
        _say(f"FAILED: restore {e.step}: {default_scrubber.scrub(str(e))}")
        return
    except Exception as e:
        _say(f"FAILED: restore: {type(e).__name__}: {default_scrubber.scrub(str(e))[:400]}")
        return
    typer.echo("DONE")
    typer.echo(json.dumps(report.to_json(), sort_keys=True, default=str))


@app.command("dry-run")
def dry_run(
    out: Annotated[Path, typer.Option(help="Markdown report to write (a new file or an "
                                      "earlier dry-run report)")],
    include_memory: Annotated[bool, typer.Option(
        "--include-memory", help="Also count Claude Code memory files (off by default, "
                                 "like the install)")] = False,
) -> None:
    """Report only: scan this computer, find secrets and suggest where each MCP runs,
    then write counts and choices to --out. Nothing is uploaded or changed."""
    from selfmcp_installer.dryrun.report import ValueInReport, render, write_report
    from selfmcp_installer.dryrun.report import dry_run as run_dry
    from selfmcp_installer.scan.options import ScanOptions
    from selfmcp_installer.upload.runtime import default_catalog

    host = host_factory()
    try:
        result = run_dry(host.os_name, host.env, catalog=default_catalog(),
                         options=ScanOptions(include_memory=include_memory))
        text = render(result)
        write_report(out, text)
    except (ValueInReport, FileExistsError) as e:
        _say(f"FAILED: dry-run: {e}")
        return
    moved = sum(result.vault_by_file.values())
    typer.echo(f"DONE: report in {out} ({len(result.scan.of('obsidian_vault'))} vault(s), "
               f"{len(result.migration.items)} MCP(s), {moved} value(s) to the vault)")


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(installer_version())


def _optional(module: str, name: str) -> Callable[..., Any] | None:
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as e:
        if e.name and module.startswith(e.name):
            return None
        raise
    return getattr(mod, name, None)


def main() -> None:
    app()
