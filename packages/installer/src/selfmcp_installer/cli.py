"""``selfmcp-install`` (ARCH §13.1). The installing agent runs ``start`` once, then loops
``status --wait 480`` until ``DONE`` or ``NEEDS_USER: <instruction>`` and relays the
instruction verbatim. Nothing reads stdin after ``start``; a password comes only through
``--password-stdin``, never as an argument.

Every command prints exactly one status line first (``DONE``, ``NEEDS_USER: ...``,
``RUNNING: <phase> (<n>/13)``, ``FAILED: <phase>: <reason>``). Exit codes: 0 for DONE,
RUNNING and NEEDS_USER; 1 for FAILED; 2 for a command not available yet.
"""

from __future__ import annotations

import asyncio
import importlib
import ipaddress
import sys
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
from selfmcp_installer.contracts.phase import NeedsUser, status_line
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

app = typer.Typer(name="selfmcp-install", no_args_is_help=True, add_completion=False)

# Seams for tests (a Windows host on any OS, a fake spawner).
host_factory: Callable[[], Host] = Host.current
spawner: Callable[..., int] = spawn_daemon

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


@app.command()
def start(
    host: Annotated[str | None, typer.Option(help="Server IP address or host name")] = None,
    user: Annotated[str, typer.Option(help="SSH user that may use sudo")] = "root",
    port: Annotated[int, typer.Option(help="SSH port")] = 22,
    password_stdin: Annotated[bool, typer.Option(
        "--password-stdin", help="Read the SSH password from stdin (one line)")] = False,
    ssh_key: Annotated[Path | None, typer.Option(help="Use this SSH key instead of a "
                                                  "password")] = None,
    reset_host_key: Annotated[bool, typer.Option(
        help="Accept a changed server key (only after you reinstalled the server)")] = False,
    local: Annotated[bool, typer.Option("--local", help="Install on this computer with "
                                         "Docker Desktop instead of a server")] = False,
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
    """Start the install in the background and open the installer window."""
    password = _read_password(password_stdin)
    settings = _settings_ok(provision_settings)
    if local == bool(host):
        _say("FAILED: preflight: give --host <server address>, or --local for this "
             "computer")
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
        mode="cloud", host=host, ssh_user=user, ssh_port=port)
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
    h.save(state)
    for w in warnings:
        h.log(f"warning: {w}")
    args = _extra_args(ssh_key, False, bundle_dir, app_image, False, vaultd_image,
                       settings, release_feed, release_channel)
    h.save_launch(args)
    spawner(h, password=password,
            extra_args=[*args, *(["--reset-host-key"] if reset_host_key else []),
                        *(["--no-browser"] if no_browser else [])])
    typer.echo(status_line(state))
    typer.echo("Next: selfmcp-install status --wait 480")


def _same_target(a: Target, b: Target) -> bool:
    if a.mode != b.mode:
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
    if state.done:
        _say("DONE")
        return
    if h.daemon_alive():
        h.request(REOPEN)
        h.request(RETRY)
        _say(read_status(h))
        return
    given = _extra_args(None, False, bundle_dir, app_image, False, vaultd_image)
    # the options `start` was given (images, key, settings) unless overridden here
    args = given or h.launch_args()
    spawner(h, password=password,
            extra_args=[*args, *(["--no-browser"] if no_browser else [])])
    typer.echo(status_line(state))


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
