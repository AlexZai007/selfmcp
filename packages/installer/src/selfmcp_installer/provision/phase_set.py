"""Phases 1, 3 and 4 of ARCH §13.3 for the install daemon (WS-Provision, ADR 0064).

``phases(ctx)`` is what the daemon collects (``daemon.PHASE_PROVIDERS``):

1. ``preflight`` (this computer): OS, uv, free disk, ``~/.selfmcp`` writable, TCP to the
   server's SSH port. A sandbox that blocks either is a ``NEEDS_USER`` with a plain
   instruction, never a crash.
3. ``ssh``: the host key is fetched *before* any password is sent and shown in the wizard
   (TOFU, S20); the password (``--password-stdin`` or the wizard, memory only) logs in
   once as the initial user, which creates the admin user with the installer key; then a
   fresh key login must work. Nothing after this phase uses the password. With
   ``--ssh-key`` and no password, that key logs in as the initial user first (providers
   that put the owner's key on root and set no password, ADR 0086).
4. ``provision``: everything else of §13.4 over the key (``provision.provision``); the
   canonical URL lands in ``target.canonical_url``.

It also gives the daemon the server copy store and the owner setup token over SSH, for
cloud installs only (local mode keeps its own).

Installer settings beyond the state: ``ctx.ssh_key_path``, ``ctx.bundle_dir``,
``ctx.app_image`` and ``ctx.extra["provision"]`` (a mapping merged into the
``ProvisionConfig``: test CAs, image archives, the fake VPS knobs).
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

import asyncssh
from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser, Phase, PhaseFailed
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.provision import here
from selfmcp_installer.provision import release as rel
from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.config import ProvisionConfig, is_hostname
from selfmcp_installer.provision.report import NeedsUser as ProvisionNeedsUser
from selfmcp_installer.provision.report import ProvisionError
from selfmcp_installer.provision.runner import provision
from selfmcp_installer.ssh import (
    AuthFailed,
    HostKeyChanged,
    KnownHosts,
    SSHError,
    SSHSession,
    Unreachable,
    connect,
    default_key_path,
    ensure_keypair,
    fetch_host_key,
    public_key_line,
)

if TYPE_CHECKING:
    from selfmcp_installer.daemon import FlowContext, Host

MIN_DISK_FREE = 1 * 1024**3  # local: backups of client configs, scan output, the wheel
MIN_MACOS = (13, 0)
WIN11_BUILD = 22000
DEPLOY_DIR = "/opt/selfmcp"
HOST_KEY_CHANGED = (
    "the server's identity (SSH host key) changed since the last run. If you reinstalled "
    "the server, run the installer again with --reset-host-key. If you did not, stop: "
    "someone may be intercepting the connection.")


# --------------------------------------------------------------------------- settings
# Settings that choose the release; they are read here and never reach ProvisionConfig.
RELEASE_KEYS = ("release_feed", "release_channel", "release_key")


@dataclass
class Settings:
    """Where the installer keeps its key and known hosts, and what it deploys."""

    key_path: Path
    known_hosts: Path
    bundle_dir: Path | None
    app_image: str | None = None
    reset_host_key: bool = False
    extra: Mapping[str, Any] = field(default_factory=dict)
    # the verified release (memory only; re-read after a daemon restart)
    resolved: rel.ResolvedRelease | None = None

    @classmethod
    def of(cls, ctx: FlowContext) -> Settings:
        key = ctx.ssh_key_path or default_key_path(ctx.host.home())
        return cls(key_path=key, known_hosts=ctx.home.root / "known_hosts",
                   bundle_dir=ctx.bundle_dir or repo_bundle(), app_image=ctx.app_image,
                   reset_host_key=ctx.reset_host_key,
                   extra=dict(ctx.extra.get("provision") or {}))

    # ------------------------------------------------------------------ release
    @property
    def release_feed(self) -> str:
        """The feed a cloud install takes its images from ("" = none). Default: the
        project's feed for a prod install with no images given; a source checkout
        (images, archives, --app-image) and the fake VPS deploy what they are given
        unless a feed is named."""
        if "release_feed" in self.extra:
            return str(self.extra["release_feed"] or "")
        if (self.extra.get("env", "prod") == "prod" and not self.app_image
                and not self.extra.get("images")):
            return rel.DEFAULT_FEED
        return ""

    @property
    def release_channel(self) -> rel.Channel:
        ch = self.extra.get("release_channel") or rel.DEFAULT_CHANNEL
        if ch not in ("alpha", "stable"):
            raise PhaseFailed(f"release channel must be alpha or stable, not {ch!r}")
        return ch  # type: ignore[no-any-return]

    def release_key(self) -> str:
        path = self.extra.get("release_key")
        if path:
            try:
                return Path(str(path)).expanduser().read_text("utf-8")
            except OSError as e:
                raise PhaseFailed(f"the release key {path} cannot be read ({e})") from None
        key = rel.shipped_key(self.bundle_dir)
        if key is None:
            raise PhaseFailed("the release key is missing from the installer "
                              "(release-keys/release.pub); reinstall the installer")
        return key

    async def resolve(self, ui: WizardBridge | None = None) -> rel.ResolvedRelease | None:
        """The signed release to deploy, verified (cached), or None (explicit images)."""
        feed = self.release_feed
        if not feed:
            return None
        if self.resolved is not None:
            return self.resolved
        channel = self.release_channel
        try:
            got = await resolve_release(feed, channel, self.release_key())
        except rel.ReleaseUnavailable as e:
            raise NeedsUser(rel.unreachable_text(feed, channel, str(e))) from None
        except rel.ReleaseRejected as e:
            raise PhaseFailed(rel.rejected_text(feed, str(e))) from None
        self.resolved = got
        if ui is not None:
            ui.progress(f"release {got.label}: signature verified")
        return got

    def config(self, state: InstallState, *, password: SecretStr | None = None,
               release: rel.ResolvedRelease | None = None) -> ProvisionConfig:
        t = state.target
        if self.bundle_dir is None:
            raise PhaseFailed("the deploy bundle was not found (installer package broken)")
        data: dict[str, Any] = {
            "host": t.host, "port": t.ssh_port, "user": t.ssh_user,
            "admin_user": t.admin_user, "key_path": self.key_path,
            "known_hosts_path": self.known_hosts, "bundle_dir": self.bundle_dir,
            "deploy_dir": DEPLOY_DIR,
        }
        if t.public_ip:  # on the server itself: host is its own sshd on 127.0.0.1
            data["public_ip"] = t.public_ip
        domain = state.phases["ssh"].detail.get("domain")
        if isinstance(domain, str) and domain:
            data["site_address"] = domain
        # precedence: the release's defaults < --app-image < the settings file
        if release is not None:
            data.update(release.provision_settings())
        if self.app_image:
            data["images"] = {**data.get("images", {}), "app": {"ref": self.app_image}}
        extra = {k: v for k, v in self.extra.items() if k not in RELEASE_KEYS}
        if "images" in extra and "images" in data:
            extra["images"] = {**data["images"], **extra["images"]}
        data.update(extra)
        if password is not None:
            data["password"] = password
        try:
            cfg = ProvisionConfig.model_validate(data)
        except ValueError as e:
            if "vault_bundle_dir" in str(e):
                raise PhaseFailed(RELEASE_GAP.format(
                    what="the vaultd compose files (compose.vaultd.yaml, "
                         "compose.peers.yaml)")) from None
            raise PhaseFailed(f"provisioning settings are invalid: {e}") from None
        return cfg


async def resolve_release(feed: str, channel: rel.Channel, key: str
                          ) -> rel.ResolvedRelease:
    """Seam for tests (the real one reads the network)."""
    return await rel.resolve(feed, channel, key)


def release_check(cfg: ProvisionConfig) -> None:
    """A server cannot pull a local ``:dev`` tag: such an image needs an archive to upload
    (a source checkout run), or the install takes its images from a release."""
    local = sorted(n for n, spec in cfg.images.items()
                   if spec.archive is None and spec.ref.endswith(":dev"))
    if cfg.env == "prod" and local:
        raise PhaseFailed(RELEASE_GAP.format(what="published images for " + ", ".join(local)))


# Fail early and plainly instead of a validation error or a failed `docker pull`.
RELEASE_GAP = ("this install cannot set up a cloud server: it lacks {what}. Leave out "
               "the image settings to install the latest signed release, or run it from "
               "a source checkout with locally built images (make vps-install)")


def repo_bundle() -> Path | None:
    """The wheel's deploy bundle (with the vaultd overlays, ADR 0070), else ``deploy/`` of
    a source checkout."""
    from selfmcp_installer.localmode.stack import repo_bundle as shipped_or_checkout

    return shipped_or_checkout()


# --------------------------------------------------------------------------- phase 1
def uvx_path(kind: str, home: PurePath) -> PurePath:
    """Where the README's uv install puts ``uvx`` (called by absolute path, ARCH §13.1)."""
    if kind == "windows":
        return PureWindowsPath(str(home)) / ".local" / "bin" / "uvx.exe"
    return PurePosixPath(home.as_posix()) / ".local" / "bin" / "uvx"


def os_check(host: Host) -> tuple[bool, str]:
    """(supported, plain description). Windows 10 / arm64 are best effort (§22 D4)."""
    if host.kind == "macos":
        got = host.runner(["sw_vers", "-productVersion"], timeout=15).text().strip()
        m = re.match(r"(\d+)\.(\d+)?", got + ".0")
        ver = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
        return ver >= MIN_MACOS, f"macOS {got or '?'}"
    if host.kind == "windows":
        got = host.runner(["cmd", "/c", "ver"], timeout=15).text()
        m = re.search(r"\d+\.\d+\.(\d+)", got)
        build = int(m.group(1)) if m else 0
        name = "Windows 11" if build >= WIN11_BUILD else "Windows 10 or older"
        return build >= WIN11_BUILD, f"{name} (build {build or '?'})"
    return True, "Linux (CI only)"


def _exists(p: PurePath) -> bool:
    return Path(str(p)).exists()


def _writable(root: Path) -> bool:
    return os.access(root if root.exists() else root.parent, os.W_OK)


async def tcp_reachable(host: str, port: int, budget: float = 10.0) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=budget)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


@dataclass
class PreflightPhase:
    ctx: FlowContext
    # with settings, a cloud install reads and verifies the release here, before any
    # password is asked (None: tests of the local checks only)
    settings: Settings | None = None
    id: PhaseId = "preflight"

    def check(self, state: InstallState) -> bool:
        return False  # cheap; always re-checked on resume

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        host = self.ctx.host
        ok, desc = await asyncio.to_thread(os_check, host)
        if state.target.on_server:
            ok, desc = True, "Linux (this server)"
        ui.progress(f"this computer: {desc}" + ("" if ok else
                    " (not a supported version; continuing on a best-effort basis)"))
        home = host.home()
        uvx = uvx_path(host.kind, home)
        if not await asyncio.to_thread(_exists, uvx) and host.which("uvx") is None:
            ui.progress(f"uv not found at {uvx}; it is only needed to run the installer "
                        "again later")
        root = self.ctx.home.root
        if not await asyncio.to_thread(_writable, root):
            raise NeedsUser(f"the installer cannot write to {root}. If the agent runs in a "
                            "sandbox, approve the installer command with file access; "
                            "otherwise check the folder's permissions, then resume")
        free = host.disk_free(home)
        if free < MIN_DISK_FREE:
            raise NeedsUser(f"free at least 1 GB of disk space on this computer (now "
                            f"{free // 1024**2} MB free), then resume")
        detail: dict[str, str | int | bool | None] = {"os": desc, "os_supported": ok,
                                                      "disk_free_mb": free // 1024**2}
        t = state.target
        if t.mode == "cloud" and t.host:
            if not await tcp_reachable(t.host, t.ssh_port):
                raise NeedsUser(
                    f"this computer cannot reach {t.host} on port {t.ssh_port}. If the "
                    "agent runs in a sandbox (Codex), approve the installer command with "
                    "network access; otherwise check the server address and that the "
                    "server is running, then resume")
            detail["ssh_reachable"] = True
            if self.settings is not None:
                got = await self.settings.resolve(ui)
                if got is not None:
                    detail["release"] = got.release.version
                    detail["release_seq"] = got.release.seq
        return state.with_phase("preflight", detail=detail)


# --------------------------------------------------------------------------- phase 3
def ssh_form(fingerprint: str, first_seen: bool, need_password: bool,
             domain: str | None = None) -> Form:
    fields = [FormField(
        name="fingerprint", kind="info", required=False, default=fingerprint,
        label="Server identity (SSH host key fingerprint)",
        help=("If your provider's console shows the server's SSH fingerprint, compare it "
              "with this one. They must be identical."
              if first_seen else "Matches the fingerprint recorded earlier."))]
    if first_seen:
        fields.append(FormField(
            name="fingerprint_ok", kind="choice", label="Does it match?",
            choices=(Choice(value="match", label="It matches"),
                     Choice(value="cannot_check", label="My provider does not show it"),
                     Choice(value="different", label="It is different (stop)"))))
    if need_password:
        fields.append(FormField(
            name="password", kind="secret", label="SSH password of the server",
            help="Used once to install a key; password login is switched off afterwards."))
    fields.append(FormField(
        name="domain", kind="text", required=False, default=domain,
        label="Your own domain (optional)",
        help="Only if its DNS A record already points to this server; otherwise a free "
             "name is used and you can change it later in the panel."))
    return Form(id="ssh", phase="ssh", title="Connect to your server", fields=tuple(fields))


@dataclass
class SshPhase:
    ctx: FlowContext
    settings: Settings
    id: PhaseId = "ssh"
    max_password_tries: int = 3

    def check(self, state: InstallState) -> bool:
        return bool(state.phases["ssh"].detail.get("key_login")) and \
            self.settings.key_path.exists()

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        if state.target.on_server:
            return await self._on_server(state, ui)
        t = state.target
        assert t.host is not None
        s = self.settings
        known = KnownHosts(s.known_hosts)
        if s.reset_host_key and known.forget(t.host, t.ssh_port):
            ui.progress("forgot the recorded server identity (--reset-host-key)")
        try:
            server_key = await fetch_host_key(t.host, t.ssh_port)
        except Unreachable as e:
            raise NeedsUser(f"cannot open an SSH connection to {t.host}:{t.ssh_port} "
                            f"({e}); check the address and that the server is running, "
                            "then resume") from None
        fingerprint = str(server_key.get_fingerprint("sha256"))
        recorded = known.lookup(t.host, t.ssh_port)
        first_seen = recorded is None
        if not first_seen and _key_words(recorded) != _key_words(_line(server_key)):
            raise NeedsUser(HOST_KEY_CHANGED)
        key_existed = s.key_path.exists()
        try:
            key = ensure_keypair(s.key_path)
        except (asyncssh.KeyImportError, ValueError) as e:
            raise NeedsUser(f"cannot read the SSH key {s.key_path.name} ({e}); it may have "
                            "a passphrase. Give a key without a passphrase with --ssh-key, "
                            "or leave --ssh-key out to use the installer's own key, then "
                            "resume") from None
        cfg_probe = s.config(state)  # validates host/user names before any login
        detail = dict(state.phases["ssh"].detail)
        # Re-run or --ssh-key: the key may already be accepted.
        if not first_seen and await _key_login_ok(cfg_probe, known, key):
            ui.progress(f"logged in with the installer key ({fingerprint})")
            detail.update(key_login=True, fingerprint=fingerprint)
            return _with_target(state, fingerprint, detail)
        password = self.ctx.ssh_password
        # Providers that install the owner's key for root (no root password at all): with
        # --ssh-key and no password, that key logs in as the initial user first (ADR 0086).
        # A path that did not exist got a fresh key just now: no provider knows it.
        key_first = (self.ctx.ssh_key_path is not None and password is None
                     and key_existed)
        tries = 0
        while True:
            ans = None
            ask_password = (password is None and not key_first) or tries > 0
            if first_seen or ask_password:
                given = detail.get("domain")
                ans = await ui.ask(ssh_form(fingerprint, first_seen, ask_password,
                                            given if isinstance(given, str) else None))
                if ans.values.get("fingerprint_ok") == "different":
                    raise PhaseFailed("the server's fingerprint does not match the one "
                                      "your provider shows; nothing was sent to it")
                domain = str(ans.values.get("domain") or "").strip().lower().rstrip(".")
                if domain:
                    if not is_hostname(domain) or "." not in domain:
                        raise PhaseFailed(f"{domain!r} is not a domain name")
                    detail["domain"] = domain
                if "password" in ans.secrets:
                    password = ans.secrets["password"]
            if first_seen:
                known.record(t.host, t.ssh_port, server_key)
                first_seen = False
                detail["host_key_first_seen"] = True
            if key_first:
                key_first = False
                try:
                    await _first_login_guarded(
                        s.config(state.with_phase("ssh", detail=detail)), known, key)
                except AuthFailed:
                    ui.progress(f"the server refused the key for {t.ssh_user}; enter the "
                                "SSH password instead")
                    continue
                detail["initial_login"] = "key"
                break
            if password is None:
                raise NeedsUser("enter the server's SSH password in the installer window")
            try:
                await _first_login_guarded(s.config(state.with_phase("ssh", detail=detail),
                                                    password=password), known, key)
                detail["initial_login"] = "password"
                break
            except AuthFailed:
                tries += 1
                password = None
                if tries >= self.max_password_tries:
                    raise NeedsUser("the server refused the SSH password three times; "
                                    "check it in your provider's console, then resume"
                                    ) from None
                ui.progress("the server refused the password; try again")
        # The password is used once (ARCH §13.4): drop it from daemon memory.
        self.ctx.ssh_password = None
        if not await _key_login_ok(cfg_probe, known, key):
            raise PhaseFailed("the installer key was installed but the server does not "
                              "accept it")
        ui.progress(f"server identity {fingerprint}; key login works")
        detail.update(key_login=True, fingerprint=fingerprint)
        return _with_target(state, fingerprint, detail)


    async def _on_server(self, state: InstallState, ui: WizardBridge) -> InstallState:
        """``start --here`` (ADR 0107): this machine's own sshd on 127.0.0.1. Its host key
        is checked against /etc/ssh (no question to ask), the admin user gets the
        installer key through a local shell, then a key login over SSH must work."""
        t = state.target
        assert t.host is not None
        s = self.settings
        known = KnownHosts(s.known_hosts)
        try:
            server_key = await fetch_host_key(t.host, t.ssh_port)
        except Unreachable as e:
            raise NeedsUser(f"the SSH server of this machine does not answer on "
                            f"{t.host}:{t.ssh_port} ({e}); check it runs (systemctl status "
                            "ssh) and the port, then resume") from None
        fingerprint = str(server_key.get_fingerprint("sha256"))
        words = _key_words(_line(server_key))
        if words not in {tuple(k) for k in here.own_host_keys()}:
            raise PhaseFailed(f"the SSH server on {t.host}:{t.ssh_port} is not this "
                              "machine's own (its key is not in /etc/ssh); nothing was sent")
        if _key_words(known.lookup(t.host, t.ssh_port)) != words:
            known.forget(t.host, t.ssh_port)  # checked locally just now
            known.record(t.host, t.ssh_port, server_key)
        try:
            key = ensure_keypair(s.key_path)
        except (asyncssh.KeyImportError, ValueError) as e:
            raise PhaseFailed(f"cannot read the installer key {s.key_path} ({e})") from None
        cfg = s.config(state)
        detail = dict(state.phases["ssh"].detail)
        if not await _key_login_ok(cfg, known, key):
            try:
                await here.bootstrap(cfg, public_key_line(key))
            except ProvisionError as e:
                raise PhaseFailed(str(e)) from None
            except SSHError as e:
                raise PhaseFailed(f"could not prepare the admin user on this server "
                                  f"({str(e).splitlines()[0][:300]})") from None
            if not await _key_login_ok(cfg, known, key):
                raise PhaseFailed("the installer key was installed but this server's sshd "
                                  "does not accept it")
            detail["initial_login"] = "local"
        ui.progress(f"this server's identity {fingerprint}; key login over "
                    f"{t.host}:{t.ssh_port} works")
        detail.update(key_login=True, fingerprint=fingerprint)
        return _with_target(state, fingerprint, detail)


def _line(key: Any) -> str:
    return str(key.export_public_key("openssh").decode("ascii"))


def _key_words(line: str | None) -> tuple[str, ...]:
    """(algorithm, base64) of a known_hosts or public key line."""
    if not line:
        return ()
    words = line.split()
    for i, w in enumerate(words):
        if w.startswith(("ssh-", "ecdsa-", "sk-")):
            return tuple(words[i:i + 2])
    return tuple(words[-2:])


async def _key_login_ok(cfg: ProvisionConfig, known: KnownHosts, key: Any) -> bool:
    try:
        async with await connect(cfg.host, cfg.port, cfg.admin_user, known_hosts=known,
                                 client_key=key) as sess:
            return (await sess.run("true", check=False)).ok
    except AuthFailed:
        return False


async def _first_login(cfg: ProvisionConfig, known: KnownHosts, key: Any) -> None:
    """Once as the initial user, with the password or (no password) the given key:
    server preflight + admin user with the installer key."""
    session: SSHSession = await connect(
        cfg.host, cfg.port, cfg.user, known_hosts=known,
        password=cfg.password.get_secret_value() if cfg.password is not None else None,
        client_key=key if cfg.password is None else None)
    async with session:
        ctx = st.StepContext(cfg, session, await st.detect_container(session))
        await st.preflight(ctx)
        await st.admin_user(ctx, public_key_line(key))


async def _first_login_guarded(cfg: ProvisionConfig, known: KnownHosts, key: Any) -> None:
    """``_first_login`` with the phase's error mapping; ``AuthFailed`` passes through."""
    try:
        await _first_login(cfg, known, key)
    except HostKeyChanged:
        raise NeedsUser(HOST_KEY_CHANGED) from None
    except ProvisionError as e:  # preflight on the server: OS, RAM, CPU
        raise PhaseFailed(str(e)) from None


def _with_target(state: InstallState, fingerprint: str,
                 detail: dict[str, Any]) -> InstallState:
    target = state.target.model_copy(update={"host_fingerprint": fingerprint})
    return state.touch(target=target).with_phase("ssh", detail=detail)


# --------------------------------------------------------------------------- phase 4
@dataclass
class ProvisionPhase:
    ctx: FlowContext
    settings: Settings
    id: PhaseId = "provision"

    def check(self, state: InstallState) -> bool:
        return False  # provisioning is idempotent and cheap to verify on resume

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        release = await self.settings.resolve(ui)
        # key only: the password was used in phase 3
        cfg = self.settings.config(state, release=release)
        release_check(cfg)
        try:
            report = await provision(cfg, server_copy=state.server_copy())
        except ProvisionNeedsUser as e:
            raise NeedsUser(str(e)) from None
        except (ProvisionError, SSHError) as e:
            raise PhaseFailed(str(e)) from None
        for note in report.notes:
            ui.progress(f"hostname: {note}")
        ui.progress(f"server ready at {report.url}")
        url = report.url.rstrip("/") + "/mcp"
        target = state.target.model_copy(update={"canonical_url": url})
        detail: dict[str, Any] = {
            "url": report.url, "hostname": report.hostname_kind or None,
            "changed": len(report.changed), "skipped": len(report.skipped),
            "seconds": int(report.seconds)}
        if release is not None:
            detail.update(release=release.release.version, release_seq=release.release.seq,
                          channel=release.channel)
        if any(s.name == "sshd_hardening" and s.status in ("ok", "changed")
               for s in report.steps):
            # sshd_hardening proved password SSH is refused live (recovery kit reads it).
            detail["password_auth_disabled"] = True
        return state.touch(target=target).with_phase("provision", detail=detail)


# --------------------------------------------------------------------------- daemon seams
@dataclass
class SshServerState:
    """``ServerStateStore`` over SSH: ``/opt/selfmcp/install-state.json`` (O14)."""

    ctx: FlowContext
    settings: Settings

    def _target(self) -> Any:
        try:
            local = self.ctx.home.load()
        except Exception:
            return None
        if local is None or local.target.mode != "cloud" or not local.target.host:
            return None
        return local.target

    async def _session(self) -> SSHSession | None:
        t = self._target()
        if t is None or not self.settings.key_path.exists():
            return None
        known = KnownHosts(self.settings.known_hosts)
        if known.lookup(t.host, t.ssh_port) is None:
            return None
        try:
            return await connect(t.host, t.ssh_port, t.admin_user, known_hosts=known,
                                 client_key=ensure_keypair(self.settings.key_path))
        except AuthFailed:
            return None

    async def pull(self) -> Mapping[str, Any] | None:
        import json

        sess = await self._session()
        if sess is None:
            return None
        async with sess:
            raw = await sess.read_file(f"{DEPLOY_DIR}/install-state.json")
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) and "schema" in data else None

    async def push(self, data: Mapping[str, Any]) -> None:
        import json

        sess = await self._session()
        if sess is None:
            return
        async with sess:
            if not (await sess.run(f"test -d {DEPLOY_DIR}", check=False)).ok:
                return  # provisioning has not created the deploy directory yet
            await sess.write_file(f"{DEPLOY_DIR}/install-state.json",
                                  (json.dumps(dict(data), indent=2) + "\n").encode(),
                                  mode="0600")


@dataclass
class SshSetupToken:
    """The one-time owner setup token from the server's app container (memory only)."""

    store: SshServerState

    async def __call__(self) -> SecretStr:
        sess = await self.store._session()
        if sess is None:
            raise PhaseFailed("cannot reach the server with the installer key")
        async with sess:
            res = await sess.run(f"cd {DEPLOY_DIR} && docker compose exec -T app selfmcp "
                                 "admin setup-token", check=False)
        token = res.stdout.strip()
        if not res.ok or not token or "\n" in token:
            raise PhaseFailed("the server did not issue an owner setup token")
        return SecretStr(token)


def _cloud(ctx: FlowContext) -> bool:
    try:
        local = ctx.home.load()
    except Exception:
        return False
    return local is not None and local.target.mode == "cloud"


def phases(ctx: FlowContext) -> list[Phase]:
    settings = Settings.of(ctx)
    if _cloud(ctx):
        store = SshServerState(ctx, settings)
        if ctx.server_state is None:
            ctx.server_state = store
        if ctx.setup_token is None:
            ctx.setup_token = SshSetupToken(store)
    return [PreflightPhase(ctx, settings), SshPhase(ctx, settings),
            ProvisionPhase(ctx, settings)]
