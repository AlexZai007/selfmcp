"""Provisioning steps (ARCHITECTURE §13.4). Each step is idempotent: it inspects the
server first and returns ``ok`` when nothing had to change, ``changed`` otherwise.

Steps talk to the server only through the ``Remote`` protocol, so unit tests can
drive them with a scripted fake.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Protocol

from selfmcp_installer.provision import render
from selfmcp_installer.provision import tls as tl
from selfmcp_installer.provision.config import (
    BACKUP_OVERLAY,
    BACKUP_SCRIPT,
    BACKUP_UNITS,
    OPS_OVERLAY,
    UPDATER_OVERLAY,
    VAULTD_OVERLAYS,
    ProvisionConfig,
    is_hostname,
)
from selfmcp_installer.provision.report import (
    FAKEVPS_SKIPS,
    NeedsUser,
    ProvisionError,
    StepResult,
)
from selfmcp_installer.ssh.client import CommandFailed, CommandResult

MIN_MEM_BYTES = int(1.8 * 1024**3)
# Ubuntu LTS releases the provisioner supports (ADR 0086: 26.04 verified on a real VPS).
SUPPORTED_UBUNTU = ("24.04", "26.04")
WARN_DISK_KB = 20 * 1024 * 1024
APT = ("DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -y -q "
       "-o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef "
       "-o Dpkg::Options::=--force-confold")
SSHD_DROPIN = "/etc/ssh/sshd_config.d/00-selfmcp.conf"
REVERT_UNIT = "selfmcp-sshd-revert"
UPLOAD_DIR = "/var/tmp/selfmcp-upload"  # noqa: S108 - path on the server
BASE_PACKAGES = ("ca-certificates", "curl", "gnupg", "ufw", "unattended-upgrades")
MIN_DOCKER = (26, 0)  # ARCH R33, ADR 0020 #11: bridge sockets in volume subpaths
# Accepted ``sshd -T`` values per key. OpenSSH 9.x (Ubuntu 24.04) prints the old spelling
# ``without-password``; OpenSSH 10.x (Ubuntu 26.04) prints ``prohibit-password`` (ADR 0086).
EXPECTED_SSHD: dict[str, tuple[str, ...]] = {
    "passwordauthentication": ("no",),
    "kbdinteractiveauthentication": ("no",),
    "permitrootlogin": ("without-password", "prohibit-password"),
}


class Remote(Protocol):
    user: str

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900) -> CommandResult: ...
    async def sha256(self, path: str) -> str | None: ...
    async def read_file(self, path: str) -> bytes | None: ...
    async def write_file(self, path: str, data: bytes, *, mode: str = "0644",
                         owner: str = "root:root") -> bool: ...
    async def upload(self, local: Path, remote: str) -> None: ...


# Opens, uses and closes a fresh key-authenticated session; raises if that fails.
Reconnect = Callable[[], Awaitable[None]]
# Returns True when the running sshd offers no password-style auth method.
PasswordProbe = Callable[[], Awaitable[bool]]
# Laptop-side probe: (port, banner) -> reachable. With a banner the peer must send exactly
# those bytes (our throwaway responder); without one it must speak HTTP (80) or TLS (443),
# so a NAT or port proxy that accepts and drops the connection does not count.
PortProbe = Callable[[int, bytes | None], Awaitable[bool]]


def unix_text(data: bytes) -> bytes:
    """A local text file as the Linux host must get it: LF line endings.

    The bundle is text (scripts, units, YAML, PEM). On Windows the local copy can carry
    CRLF (git ``core.autocrlf``, editors), and a ``\r`` after a shebang or inside an env
    value breaks the host. Image archives go through ``Remote.upload`` and are never
    passed here."""
    return data.replace(b"\r\n", b"\n")


def overlay_bytes(data: bytes) -> bytes:
    """An overlay file as the host must get it. Overlays may hold binary files (source
    archives, keystores): only what decodes as text without a NUL byte gets LF endings,
    anything else is copied byte for byte."""
    if b"\0" in data:
        return data
    try:
        data.decode()
    except UnicodeDecodeError:
        return data
    return unix_text(data)


@dataclass
class StepContext:
    cfg: ProvisionConfig
    remote: Remote
    in_container: bool = False
    # Hostname/TLS chain (chain mode): the candidate and issuer the deploy files render.
    site: tl.Candidate | None = None
    issuer: tl.Issuer | None = None
    candidates: list[tl.Candidate] | None = None
    hostname: tl.HostnameRecord | None = None
    # Server time (epoch seconds) before the files were deployed: Caddy log lines from
    # then on belong to this run.
    since: int = 0
    # deploy_files wrote a new Caddyfile that the running Caddy has not loaded yet.
    caddyfile_changed: bool = False
    # A working install that this run moves to another hostname: its Caddyfile and .env
    # as they were before deploy_files, put back if the move fails (hostname_tls).
    saved_site: dict[str, bytes | None] = field(default_factory=dict)

    @property
    def fakevps(self) -> bool:
        return self.cfg.env == "fakevps"

    def skip(self, name: str, reason: str) -> StepResult | None:
        """A logged skip, allowed only on a fake VPS and only for the known list."""
        if not self.fakevps:
            return None
        if name not in FAKEVPS_SKIPS:  # pragma: no cover - programming error
            raise ProvisionError(f"step {name} may not be skipped")
        return StepResult(name, "skipped", f"fakevps: {reason}")

    def bundle(self, rel: str) -> bytes:
        return unix_text((self.cfg.bundle_dir / rel).read_bytes())

    def path(self, rel: str) -> str:
        return f"{self.cfg.deploy_dir}/{rel}"

    @property
    def public_url(self) -> str:
        return self.site.url if self.site is not None else self.cfg.public_url

    async def compose(self, args: str, *, check: bool = True,
                      time_limit: float | None = 900) -> CommandResult:
        return await self.remote.run(
            f"cd {shlex.quote(self.cfg.deploy_dir)} && docker compose {args}",
            check=check, time_limit=time_limit)


def _ok(name: str, changed: bool, detail: str = "") -> StepResult:
    return StepResult(name, "changed" if changed else "ok", detail)


# --------------------------------------------------------------------------- probe
async def detect_container(remote: Remote) -> bool:
    res = await remote.run("systemd-detect-virt --container 2>/dev/null || true", check=False)
    kind = res.stdout.strip()
    return bool(kind) and kind != "none"


async def preflight(ctx: StepContext) -> StepResult:
    r = ctx.remote
    osr = render.parse_env((await r.run("cat /etc/os-release")).stdout)
    os_id, version = osr.get("ID", "").strip('"'), osr.get("VERSION_ID", "").strip('"')
    if os_id != "ubuntu" or version not in SUPPORTED_UBUNTU:
        raise ProvisionError(f"need Ubuntu {' or '.join(SUPPORTED_UBUNTU)}, found "
                             f"{os_id} {version}")
    arch = (await r.run("uname -m")).stdout.strip()
    if arch not in ("x86_64", "aarch64"):
        raise ProvisionError(f"unsupported CPU architecture {arch}")
    mem_kb = int(re.search(r"MemTotal:\s+(\d+)", (await r.run("cat /proc/meminfo")).stdout)
                 .group(1))  # type: ignore[union-attr]
    mem = mem_kb * 1024
    limit = (await r.run("cat /sys/fs/cgroup/memory.max 2>/dev/null || echo max",
                         check=False)).stdout.strip()
    if limit.isdigit():
        mem = min(mem, int(limit))
    if mem < MIN_MEM_BYTES:
        raise ProvisionError(f"need at least 1.8 GB RAM, found {mem / 1024**3:.2f} GB")
    disk_kb = int((await r.run("df -Pk / | awk 'NR==2{print $4}'")).stdout.strip() or 0)
    detail = f"ubuntu {version} {arch}, {mem / 1024**3:.1f} GB RAM, {disk_kb // 1024**2} GB free"
    if disk_kb < WARN_DISK_KB:
        detail += " (warning: less than 20 GB free disk)"
    if ctx.fakevps and not ctx.in_container:
        raise ProvisionError("env=fakevps but the target is not a container; refusing to skip "
                             "production steps on a real machine")
    return StepResult("preflight", "ok", detail)


# --------------------------------------------------------------------------- admin user
async def admin_user(ctx: StepContext, pubkey: str) -> StepResult:
    """Sudo user + authorized key. Runs as root (first run) or via sudo (re-runs)."""
    r, user = ctx.remote, ctx.cfg.admin_user
    changed = False
    if not (await r.run(f"id -u {user}", check=False)).ok:
        await r.run(f"useradd --create-home --shell /bin/bash {user}")
        changed = True
    home = (await r.run(f"getent passwd {user} | cut -d: -f6")).stdout.strip()
    sudoers = f"{user} ALL=(ALL) NOPASSWD:ALL\n".encode()
    if await r.sha256(f"/etc/sudoers.d/90-{user}") != hashlib.sha256(sudoers).hexdigest():
        await r.run(f"t=$(mktemp) && cat > \"$t\" && visudo -cqf \"$t\" && "
                    f"install -m 0440 -o root -g root \"$t\" /etc/sudoers.d/90-{user}; "
                    f"rc=$?; rm -f \"$t\"; exit $rc", input=sudoers)
        changed = True
    ak = f"{home}/.ssh/authorized_keys"
    current = (await r.read_file(ak) or b"").decode()
    if pubkey not in current.splitlines():
        await r.run(f"install -d -m 0700 -o {user} -g {user} {home}/.ssh")
        data = (current.rstrip("\n") + "\n" if current.strip() else "") + pubkey + "\n"
        await r.write_file(ak, data.encode(), mode="0600", owner=f"{user}:{user}")
        changed = True
    return _ok("admin_user", changed, f"sudo user {user} with installer key")


# --------------------------------------------------------------------------- apt / packages
async def wait_apt(ctx: StepContext) -> StepResult:
    r = ctx.remote
    if (await r.run("command -v cloud-init", check=False)).ok:
        await r.run("cloud-init status --wait >/dev/null || true", time_limit=1200)
        return StepResult("wait_apt", "ok", "cloud-init finished")
    return StepResult("wait_apt", "ok", "no cloud-init; dpkg locks are awaited by apt itself")


async def _missing(r: Remote, packages: tuple[str, ...]) -> list[str]:
    out = []
    for pkg in packages:
        res = await r.run(f"dpkg-query -W -f='${{Status}}' {pkg} 2>/dev/null", check=False)
        if "install ok installed" not in res.stdout:
            out.append(pkg)
    return out


async def base_packages(ctx: StepContext) -> StepResult:
    missing = await _missing(ctx.remote, BASE_PACKAGES)
    if not missing:
        return StepResult("base_packages", "ok")
    await ctx.remote.run(f"{APT} update && {APT} install --no-install-recommends "
                         + " ".join(missing), time_limit=1800)
    return StepResult("base_packages", "changed", "installed " + " ".join(missing))


DOCKER_REPO = (
    "install -m 0755 -d /etc/apt/keyrings && "
    "curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && "
    "chmod a+r /etc/apt/keyrings/docker.asc && "
    "echo \"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] "
    "https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) "
    "stable\" > /etc/apt/sources.list.d/docker.list"
)


def parse_version(text: str) -> tuple[int, int]:
    m = re.match(r"\s*v?(\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


async def _docker_version(r: Remote) -> str:
    out = (await r.run("docker version --format '{{.Server.Version}}'", check=False)).stdout
    version = out.strip()
    if parse_version(version) < MIN_DOCKER:
        raise ProvisionError(f"Docker Engine {version or '?'} is too old; SelfMCP needs "
                             f"{MIN_DOCKER[0]}.{MIN_DOCKER[1]} or newer")
    return version


async def docker(ctx: StepContext) -> StepResult:
    r = ctx.remote
    if (await r.run("docker compose version >/dev/null 2>&1 && "
                    "systemctl is-active --quiet docker", check=False)).ok:
        return StepResult("docker", "ok", f"engine {await _docker_version(r)}")
    if (await r.run("command -v dockerd", check=False)).ok:
        await r.run("systemctl enable --now docker containerd")
        return StepResult("docker", "changed", f"started engine {await _docker_version(r)}")
    source = "docker apt repository"
    try:
        await r.run(f"{DOCKER_REPO} && {APT} update && {APT} install docker-ce docker-ce-cli "
                    "containerd.io docker-compose-plugin", time_limit=1800)
    except CommandFailed:  # Docker's repository unreachable -> Ubuntu packages (O13)
        source = "Ubuntu docker.io (fallback)"
        await r.run(f"rm -f /etc/apt/sources.list.d/docker.list && {APT} update && "
                    f"{APT} install docker.io docker-compose-v2", time_limit=1800)
    await r.run("systemctl enable --now docker containerd")
    await r.run("docker compose version")
    return StepResult("docker", "changed",
                      f"installed engine {await _docker_version(r)} from {source}")


# --------------------------------------------------------------------------- updates
UNATTENDED_PERIODIC = b"""// Written by selfmcp-install: daily lists + unattended security upgrades.
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
"""
UNATTENDED_POLICY = b"""// Written by selfmcp-install (ARCH 13.4): security only, never reboots.
#clear Unattended-Upgrade::Allowed-Origins;
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Allowed-Origins {
	"${distro_id}:${distro_codename}-security";
	"${distro_id}ESMApps:${distro_codename}-apps-security";
	"${distro_id}ESM:${distro_codename}-infra-security";
};
Unattended-Upgrade::Automatic-Reboot "false";
"""
UNATTENDED_FILES = (("/etc/apt/apt.conf.d/20auto-upgrades", UNATTENDED_PERIODIC),
                    ("/etc/apt/apt.conf.d/52selfmcp-unattended-upgrades", UNATTENDED_POLICY))


async def unattended_upgrades(ctx: StepContext) -> StepResult:
    """Security-only unattended upgrades, automatic reboot off (the package itself comes
    with ``base_packages``)."""
    r = ctx.remote
    changed = False
    for path, data in UNATTENDED_FILES:
        changed = await r.write_file(path, data) or changed
    if not (await r.run("systemctl is-enabled --quiet unattended-upgrades", check=False)).ok:
        await r.run("systemctl enable --now unattended-upgrades >/dev/null 2>&1", check=False)
        changed = True
    dump = (await r.run("apt-config dump Unattended-Upgrade", check=False)).stdout
    if "-security" not in dump or re.search(r'Allowed-Origins:: "[^"]*-updates"', dump) \
            or 'Automatic-Reboot "false"' not in dump:
        raise ProvisionError("unattended-upgrades is not security-only with reboots off")
    return _ok("unattended_upgrades", changed, "security only, automatic reboot off")


# --------------------------------------------------------------------------- host tuning
async def swapfile(ctx: StepContext) -> StepResult:
    if s := ctx.skip("swapfile", "container has no swap device"):
        return s
    r = ctx.remote
    if (await r.run("swapon --show --noheadings | grep -q .", check=False)).ok:
        return StepResult("swapfile", "ok", "swap present")
    await r.run("fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && "
                "swapon /swapfile && (grep -q '^/swapfile ' /etc/fstab || "
                "echo '/swapfile none swap sw 0 0' >> /etc/fstab)")
    return StepResult("swapfile", "changed", "2 GB /swapfile")


async def ntp(ctx: StepContext) -> StepResult:
    if s := ctx.skip("ntp", "clock is the container host's"):
        return s
    r = ctx.remote
    if (await r.run("timedatectl show -p NTP --value", check=False)).stdout.strip() == "yes":
        return StepResult("ntp", "ok")
    await r.run("timedatectl set-ntp true")
    return StepResult("ntp", "changed", "NTP on")


async def reboot(ctx: StepContext) -> StepResult:
    if s := ctx.skip("reboot", "simulated by service restarts"):
        return s
    if (await ctx.remote.run("test -f /var/run/reboot-required", check=False)).ok:
        return StepResult("reboot", "ok", "reboot required; deferred (never in install path)")
    return StepResult("reboot", "ok", "not required")


# --------------------------------------------------------------------------- sshd
async def sshd_effective(r: Remote) -> dict[str, str]:
    out = (await r.run("sshd -T 2>/dev/null")).stdout
    eff: dict[str, str] = {}
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        eff.setdefault(key.lower(), value.strip())
    return eff


async def sshd_ports(r: Remote) -> list[int]:
    """Every port the effective sshd config listens on (``sshd -T`` prints one per line)."""
    out = (await r.run("sshd -T 2>/dev/null")).stdout
    ports = sorted({int(v) for k, _, v in (ln.partition(" ") for ln in out.splitlines())
                    if k.lower() == "port" and v.strip().isdigit()})
    if not ports:
        raise ProvisionError("could not read the sshd port from `sshd -T`")
    return ports


async def _revert_timer_active(r: Remote) -> bool:
    res = await r.run(f"systemctl is-active {REVERT_UNIT}.timer", check=False)
    return res.stdout.strip() in ("active", "activating", "reloading")


async def _disarm_revert(r: Remote) -> None:
    """Cancel the auto-revert timer and prove it is gone; a silent failure here would
    restore password login two minutes after provisioning."""
    await r.run(f"systemctl stop {REVERT_UNIT}.timer")
    if await _revert_timer_active(r):
        raise ProvisionError(f"{REVERT_UNIT}.timer is still active after stop; it would "
                             "revert the sshd hardening")


async def _daemon_older_than_dropin(r: Remote) -> bool:
    """True when the running ssh service started before the drop-in was written, i.e. a
    previous run was cut off between writing it and restarting sshd."""
    # Not running (socket activation) = the next connection starts a daemon that reads
    # the current files, so that counts as current.
    res = await r.run(
        f"d=$(stat -c %Y {SSHD_DROPIN}) || exit 1; "
        "systemctl is-active --quiet ssh || { echo current; exit 0; }; "
        "t=$(systemctl show -p ActiveEnterTimestamp --value ssh); "
        "s=$(date -d \"$t\" +%s 2>/dev/null) || s=0; "
        "[ -n \"$t\" ] || s=0; "
        "if [ \"$s\" -ge \"$d\" ]; then echo current; else echo stale; fi", check=False)
    return res.stdout.strip() != "current"


async def _restart_ssh_guarded(r: Remote, reconnect: Reconnect) -> None:
    """Restart sshd under a 2-minute auto-revert timer, prove a fresh key login, disarm."""
    await r.run(f"systemctl stop {REVERT_UNIT}.timer {REVERT_UNIT}.service 2>/dev/null; "
                f"systemctl reset-failed {REVERT_UNIT}.timer {REVERT_UNIT}.service "
                "2>/dev/null; true", check=False)
    await r.run(f"systemd-run --quiet --unit={REVERT_UNIT} --on-active=120 /bin/sh -c "
                f"'rm -f {SSHD_DROPIN}; systemctl restart ssh'")
    await r.run("systemctl restart ssh")
    await reconnect()  # raises if key login broke; the timer then reverts the drop-in
    await _disarm_revert(r)


async def sshd_hardening(ctx: StepContext, reconnect: Reconnect,
                         password_rejected: PasswordProbe) -> StepResult:
    """Drop-in, ``sshd -t``, restart under a 2-minute auto-revert timer, prove a fresh key
    login, cancel the timer (verified), check ``sshd -T`` and ask the *running* daemon
    which auth methods it offers a non-root user, then lock root's password."""
    r = ctx.remote
    conf = ctx.bundle("host/00-selfmcp.conf")
    changed = False
    if await r.sha256(SSHD_DROPIN) != hashlib.sha256(conf).hexdigest():
        await r.run("mkdir -p /run/sshd")
        await r.write_file(SSHD_DROPIN, conf)
        test = await r.run("sshd -t", check=False)
        if not test.ok:
            await r.run(f"rm -f {SSHD_DROPIN}")
            raise ProvisionError(f"sshd -t rejected the hardening drop-in: {test.stderr.strip()}")
        await _restart_ssh_guarded(r, reconnect)
        changed = True
    elif await _revert_timer_active(r) or await _daemon_older_than_dropin(r):
        # A previous run stopped between writing the drop-in and disarming the timer.
        await _restart_ssh_guarded(r, reconnect)
        changed = True
    eff = await sshd_effective(r)
    wrong = {k: eff.get(k) for k, v in EXPECTED_SSHD.items() if eff.get(k) not in v}
    if wrong:
        raise ProvisionError(f"sshd -T does not show the hardening: {wrong}")
    if not await password_rejected():
        raise ProvisionError("the running sshd still offers password login after hardening")
    status = (await r.run("passwd -S root")).stdout.split()
    if len(status) < 2 or status[1] != "L":
        await r.run("passwd -l root >/dev/null")
        changed = True
    return _ok("sshd_hardening", changed, "sshd offers publickey only, root password locked")


# --------------------------------------------------------------------------- firewall
async def firewall(ctx: StepContext, reconnect: Reconnect) -> StepResult:
    """ufw: allow every port sshd really listens on (never assume 22), 80 and 443. When
    this run enables ufw, a fresh key login must still work, else ufw is disabled again."""
    r = ctx.remote
    before = (await r.run("ufw status verbose", check=False)).stdout
    ssh_ports = await sshd_ports(r)
    for port in [f"{p}/tcp" for p in ssh_ports] + ["80/tcp", "443/tcp"]:
        await r.run(f"ufw allow {port} >/dev/null")
    if "Status: active" not in before:
        await r.run("ufw --force enable >/dev/null")
        try:
            await reconnect()
        except Exception as exc:
            await r.run("ufw --force disable >/dev/null", check=False)
            raise ProvisionError(f"key login failed after enabling ufw; ufw disabled again "
                                 f"({type(exc).__name__}: {exc})") from exc
    after = (await r.run("ufw status verbose")).stdout
    changed = before != after
    script, unit = ctx.bundle("host/selfmcp-docker-user.sh"), ctx.bundle(
        "host/selfmcp-docker-user.service")
    c1 = await r.write_file("/usr/local/sbin/selfmcp-docker-user", script, mode="0755")
    c2 = await r.write_file("/etc/systemd/system/selfmcp-docker-user.service", unit)
    if c1 or c2:
        await r.run("systemctl daemon-reload && systemctl enable selfmcp-docker-user.service "
                    ">/dev/null 2>&1 && systemctl restart selfmcp-docker-user.service")
        changed = True
    elif not (await r.run("systemctl is-active --quiet selfmcp-docker-user", check=False)).ok:
        await r.run("systemctl restart selfmcp-docker-user.service")
        changed = True
    await r.run("iptables -w -C DOCKER-USER -j SELFMCP-RUNNERS")
    detail = ""
    if ctx.cfg.connectors:
        changed = await _runner_firewall(ctx) or changed
        detail = "; runner allow/input chains"
    ports = ",".join(str(p) for p in ssh_ports)
    return _ok("firewall", changed,
               f"ufw ssh {ports}/tcp, 80, 443; DOCKER-USER runner rules{detail}")


def fail2ban_jail(ports: list[int], ignore: list[str]) -> bytes:
    lines = ["# Written by selfmcp-install (ARCH 13.4). Ports come from `sshd -T`.",
             "[DEFAULT]", "banaction = iptables-multiport", "backend = systemd",
             "ignoreip = " + " ".join(["127.0.0.1/8", "::1", *ignore]), "",
             "[sshd]", "enabled = true", "mode = normal",
             "port = " + ",".join(str(p) for p in ports),
             "maxretry = 5", "findtime = 10m", "bantime = 1h", ""]
    return "\n".join(lines).encode()


async def fail2ban(ctx: StepContext) -> StepResult:
    """fail2ban for sshd on every port it listens on. On a fake VPS the test host's address
    is never banned (the e2e makes refused password attempts on purpose); logged."""
    if not ctx.cfg.fail2ban:
        return StepResult("fail2ban", "ok", "off (fail2ban: false)")
    r = ctx.remote
    changed = False
    if await _missing(r, ("fail2ban",)):
        await r.run(f"{APT} update && {APT} install --no-install-recommends fail2ban "
                    "python3-systemd", time_limit=1800)
        changed = True
    ignore: list[str] = []
    detail = ""
    if ctx.fakevps:
        peer = (await r.run("echo ${SSH_CONNECTION%% *}", check=False, sudo=False)
                ).stdout.strip()
        if re.fullmatch(r"[0-9a-fA-F.:]+", peer):
            ignore.append(peer)
            detail = f"; fakevps: never bans the test host {peer}"
    jail = fail2ban_jail(await sshd_ports(r), ignore)
    if await r.write_file("/etc/fail2ban/jail.d/00-selfmcp.local", jail):
        await r.run("systemctl enable fail2ban >/dev/null 2>&1; systemctl restart fail2ban")
        changed = True
    elif not (await r.run("systemctl is-active --quiet fail2ban", check=False)).ok:
        await r.run("systemctl restart fail2ban")
        changed = True
    for _ in range(30):
        if (await r.run("fail2ban-client status sshd >/dev/null 2>&1", check=False)).ok:
            return _ok("fail2ban", changed, "sshd jail active" + detail)
        await asyncio.sleep(1)
    raise ProvisionError("fail2ban did not start its sshd jail")


async def _runner_firewall(ctx: StepContext) -> bool:
    """Connector runners (ADR 0029 #5, ADR 0032): the watcher that applies the
    orchestrator's rule files (chains SELFMCP-ALLOW in DOCKER-USER, SELFMCP-INPUT in INPUT)
    and acks them; the orchestrator starts an allow runner only after the ack."""
    r = ctx.remote
    c1 = await r.write_file("/usr/local/sbin/selfmcp-runner-fw-rules",
                            ctx.bundle("docker-user.rules"), mode="0755")
    c2 = await r.write_file("/usr/local/sbin/selfmcp-runner-fw",
                            ctx.bundle("host/selfmcp-runner-fw.sh"), mode="0755")
    c3 = await r.write_file("/etc/systemd/system/selfmcp-runner-fw.service",
                            ctx.bundle("host/selfmcp-runner-fw.service"))
    changed = False
    if c1 or c2 or c3:
        await r.run("systemctl daemon-reload && systemctl enable selfmcp-runner-fw.service "
                    ">/dev/null 2>&1 && systemctl restart selfmcp-runner-fw.service")
        changed = True
    elif not (await r.run("systemctl is-active --quiet selfmcp-runner-fw", check=False)).ok:
        await r.run("systemctl restart selfmcp-runner-fw.service")
        changed = True
    for _ in range(30):
        if (await r.run("iptables -w -C INPUT -j SELFMCP-INPUT && "
                        "iptables -w -C DOCKER-USER -j SELFMCP-ALLOW", check=False)).ok:
            return changed
        await asyncio.sleep(1)
    raise ProvisionError("runner firewall chains did not appear (selfmcp-runner-fw)")


# --------------------------------------------------------------------------- reachability
PROVIDER_FIREWALL_DOCS = {
    "Hetzner": "https://docs.hetzner.com/cloud/firewalls/",
    "DigitalOcean": "https://docs.digitalocean.com/products/networking/firewalls/",
    "Vultr": "https://docs.vultr.com/products/network/firewall",
    "Akamai/Linode": "https://techdocs.akamai.com/cloud-computing/docs/cloud-firewall",
    "AWS Lightsail": "https://docs.aws.amazon.com/lightsail/latest/userguide/"
                     "understanding-firewall-and-port-mappings-in-amazon-lightsail.html",
    "Oracle Cloud": "https://docs.oracle.com/en-us/iaas/Content/Network/Concepts/"
                    "securitylists.htm",
}


def ports_needs_user(bad: list[int]) -> str:
    links = "; ".join(f"{k}: {v}" for k, v in PROVIDER_FIREWALL_DOCS.items())
    ports = " and ".join(str(p) for p in bad)
    return (f"open port{'s' if len(bad) > 1 else ''} {ports} (TCP, inbound) in your server "
            f"provider's firewall, then resume. How-to: {links}")


def responder_code(banner: str) -> str:
    """Throwaway responder: answers every connection on 80 and 443 with ``banner`` for at
    most 90 s, then exits."""
    return ("import socket,threading,time\n"
            f"B={banner!r}.encode()\n"
            "def s(p):\n"
            " try:\n"
            "  k=socket.socket(socket.AF_INET6)\n"
            "  k.setsockopt(socket.IPPROTO_IPV6,socket.IPV6_V6ONLY,0);a='::'\n"
            " except OSError:\n"  # IPv6 disabled on the host (ipv6.disable=1)
            "  k=socket.socket(socket.AF_INET);a='0.0.0.0'\n"
            " k.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
            " k.bind((a,p));k.listen()\n"
            " while True:\n"
            "  c=k.accept()[0]\n"
            "  try: c.sendall(B)\n"
            "  finally: c.close()\n"
            "[threading.Thread(target=s,args=(p,),daemon=True).start() for p in (80,443)]\n"
            "time.sleep(90)\n")


async def provider_probe(ctx: StepContext, probe: PortProbe) -> StepResult:
    """Ports 80/443 reachable from the laptop? (O11) While nothing listens there, a
    throwaway responder answers with a random banner that the laptop must read back; when
    Caddy already listens, the laptop must get HTTP on 80 and a TLS handshake on 443."""
    if not ctx.cfg.probe_port_map and (s := ctx.skip(
            "provider_probe", "no provider firewall in front of a container")):
        return s
    r = ctx.remote
    listening = (await r.run("ss -Hltn '( sport = :80 or sport = :443 )'", check=False)).stdout
    banner: bytes | None = None
    if not listening.strip():
        import secrets as _secrets

        text = f"selfmcp-probe {_secrets.token_hex(8)}\n"
        banner = text.encode()
        await r.run("systemctl stop selfmcp-port-probe 2>/dev/null; "
                    "systemctl reset-failed selfmcp-port-probe 2>/dev/null; "
                    "systemd-run --quiet --unit=selfmcp-port-probe python3 -c "
                    + shlex.quote(responder_code(text)), check=False)
        await asyncio.sleep(1.5)
        if not (await r.run("systemctl is-active --quiet selfmcp-port-probe",
                            check=False)).ok:
            raise ProvisionError("the port-probe responder did not start on the server "
                                 "(systemd-run python3); ports 80/443 were not tested")
    try:
        bad = [p for p in (80, 443) if not await probe(p, banner)]
    finally:
        if banner is not None:
            await r.run("systemctl stop selfmcp-port-probe", check=False)
    if bad:
        raise NeedsUser(ports_needs_user(bad))
    how = "responder banner" if banner is not None else "HTTP and TLS answers"
    return StepResult("provider_probe", "ok", f"80 and 443 reachable from this computer ({how})")


# --------------------------------------------------------------------------- deploy files
def _caddyfile(ctx: StepContext) -> bytes:
    tmpl = ctx.bundle("Caddyfile.tmpl").decode()
    if ctx.site is None or ctx.issuer is None:
        return render.render_caddyfile(tmpl, ctx.cfg).encode()
    return render.render_caddyfile(
        tmpl, ctx.cfg, site_address=ctx.site.caddy_address,
        acme_global=tl.chain_global(ctx.site, ctx.cfg.acme_email),
        site_tls=tl.site_tls(ctx.issuer)).encode()


async def write_deploy_files(ctx: StepContext, *, vault_role: bool | None = None
                             ) -> tuple[list[str], bool]:
    """Write every deploy file; returns (written names, removed something)."""
    r, cfg = ctx.remote, ctx.cfg
    await r.run(f"install -d -m 0755 {shlex.quote(cfg.deploy_dir)} "
                f"{shlex.quote(ctx.path('caddy'))} {shlex.quote(ctx.path('images'))}")
    existing = render.parse_env((await r.read_file(ctx.path(".env")) or b"").decode())
    env = render.render_compose_env(cfg, existing, public_url=ctx.public_url,
                                    vault_role=vault_role)
    files: list[tuple[str, bytes, str]] = [
        ("compose.yaml", ctx.bundle("compose.yaml"), "0644"),
        ("app-start.sh", ctx.bundle("app-start.sh"), "0644"),
        ("db-migrate.sh", ctx.bundle("db-migrate.sh"), "0644"),
        ("local-bootstrap.sh", ctx.bundle("local-bootstrap.sh"), "0644"),
        (OPS_OVERLAY, ctx.bundle("compose.ops.yaml"), "0644"),
        ("caddy/Caddyfile", _caddyfile(ctx), "0644"),
        (".env", env.encode(), "0600"),
        ("app.env", render.render_app_env(cfg).encode(), "0600"),
    ]
    roots = ((tl.PRODUCTION_ROOT, cfg.acme_root), (tl.STAGING_ROOT, cfg.acme_staging_root),
             (tl.VERIFY_ROOT, cfg.tls_verify_root))
    for name, src in roots:
        if src is not None:
            files.append((f"caddy/{name}", unix_text(src.read_bytes()), "0644"))
    if cfg.vault:
        vdir = cfg.vault_overlay_dir
        assert vdir is not None  # ProvisionConfig refuses vault without the overlays
        for name in VAULTD_OVERLAYS:
            files.append((name, unix_text((vdir / name).read_bytes()), "0644"))
    if "backup" in cfg.images:
        files.append((BACKUP_OVERLAY, ctx.bundle("compose.backup.yaml"), "0644"))
    if "updater" in cfg.images:
        files.append((UPDATER_OVERLAY, ctx.bundle("compose.updater.yaml"), "0644"))
    for name, src in sorted(cfg.overlay.items()):
        files.append((f"overlay/{name}", overlay_bytes(src.read_bytes()), "0644"))
    override = render.render_compose_override(cfg)
    removed = False
    if override:
        files.append(("compose.override.yaml", override.encode(), "0644"))
    elif (await r.run(f"test -e {ctx.path('compose.override.yaml')}", check=False)).ok:
        await r.run(f"rm -f {ctx.path('compose.override.yaml')}")
        removed = True
    written = []
    for rel, data, mode in files:
        if await r.write_file(ctx.path(rel), data, mode=mode):
            written.append(rel)
    return written, removed


async def deploy_files(ctx: StepContext) -> StepResult:
    written, removed = await write_deploy_files(ctx)
    ctx.caddyfile_changed = "caddy/Caddyfile" in written
    return _ok("deploy_files", bool(written) or removed,
               ("wrote " + ", ".join(written)) if written else "")


def backup_unit(text: bytes, deploy_dir: str) -> bytes:
    """A host unit with the deploy folder set (the job defaults to /opt/selfmcp)."""
    out = unix_text(text).decode()
    if "[Service]\n" in out:
        out = out.replace("[Service]\n", f"[Service]\nEnvironment=SELFMCP_DEPLOY_DIR="
                                         f"{deploy_dir}\n", 1)
    return out.encode()


async def backup_job(ctx: StepContext) -> StepResult:
    """The nightly backup and the weekly check (ADR 0078): host script, systemd units,
    timers enabled. Only with a ``backup`` image; otherwise nothing is placed."""
    r, cfg = ctx.remote, ctx.cfg
    if "backup" not in cfg.images:
        return _ok("backup_job", False, "no backup image: backups are not scheduled")
    changed = await r.write_file(BACKUP_SCRIPT, ctx.bundle("host/selfmcp-backup.sh"),
                                 mode="0755")
    for unit in BACKUP_UNITS:
        data = ctx.bundle(f"host/{unit}")
        if unit.endswith(".service"):
            data = backup_unit(data, cfg.deploy_dir)
        changed = await r.write_file(f"/etc/systemd/system/{unit}", data) or changed
    if changed:
        await r.run("systemctl daemon-reload")
    timers = " ".join(u for u in BACKUP_UNITS if u.endswith(".timer"))
    active = (await r.run(f"systemctl is-enabled {timers} >/dev/null 2>&1", check=False)).ok
    if changed or not active:
        await r.run(f"systemctl enable --now {timers}")
    return _ok("backup_job", changed or not active,
               "nightly backup and weekly check scheduled" if changed or not active else "")


# --------------------------------------------------------------------------- images
def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def images(ctx: StepContext) -> StepResult:
    r = ctx.remote
    actions = []
    for name, spec in sorted(ctx.cfg.images.items()):
        ref = shlex.quote(spec.ref)
        present = (await r.run(f"docker image inspect {ref} >/dev/null 2>&1", check=False)).ok
        if spec.archive is None:
            if not present:
                await r.run(f"docker pull -q {ref}", time_limit=1800)
                actions.append(f"pulled {name}")
            continue
        digest = file_sha256(spec.archive)
        marker = ctx.path(f"images/{name}.sha256")
        stored = (await r.read_file(marker) or b"").decode().strip()
        if present and stored == digest:
            continue
        await r.run(f"install -d -m 0700 -o {ctx.remote.user} {UPLOAD_DIR}")
        target = f"{UPLOAD_DIR}/{name}.tar"
        await r.upload(spec.archive, target)
        try:
            await r.run(f"docker load -q -i {target}", time_limit=1800)
        finally:
            await r.run(f"rm -f {target}", check=False)
        await r.run(f"docker image inspect {ref} >/dev/null")
        await r.write_file(marker, (digest + "\n").encode())
        actions.append(f"loaded {name}")
    return _ok("images", bool(actions), ", ".join(actions))


# --------------------------------------------------------------------------- validate + up
async def validate(ctx: StepContext) -> StepResult:
    await ctx.compose("config -q")
    caddy = shlex.quote(ctx.cfg.images["caddy"].ref)
    res = await ctx.remote.run(
        f"docker run --rm --network none -v {shlex.quote(ctx.path('caddy'))}:/etc/selfmcp-caddy:ro "
        f"{caddy} caddy validate --config /etc/selfmcp-caddy/Caddyfile --adapter caddyfile",
        check=False)
    if not res.ok:
        raise ProvisionError("Caddyfile is invalid:\n" + (res.stderr or res.stdout)[-1500:])
    return StepResult("validate", "ok", "compose config and Caddyfile valid")


async def compose_up(ctx: StepContext) -> StepResult:
    res = await ctx.compose("up -d --remove-orphans 2>&1", time_limit=1800)
    changed = render.compose_up_changed(res.stdout)
    detail = ""
    if ctx.caddyfile_changed:
        # The Caddyfile is a bind-mounted file: `up` does not recreate Caddy for it, so a
        # running Caddy would keep the old site and issuer.
        await ctx.compose("restart caddy 2>&1", time_limit=300)
        ctx.caddyfile_changed = False
        changed, detail = True, "Caddy restarted for the new Caddyfile"
    return _ok("compose_up", changed, detail)


async def healthz(ctx: StepContext) -> StepResult:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ctx.cfg.healthz_timeout
    while True:
        res = await ctx.remote.run("curl -fsS --max-time 3 http://127.0.0.1:8000/healthz",
                                   check=False)
        if res.ok:
            break
        if loop.time() > deadline:
            logs = await ctx.compose("logs --tail 40 app 2>&1", check=False)
            raise ProvisionError("app /healthz did not answer in time\n" + logs.stdout[-2000:])
        await asyncio.sleep(2)
    return StepResult("healthz", "ok", "app healthy")


async def _service_states(ctx: StepContext) -> dict[str, tuple[str, str]]:
    ps = await ctx.compose("ps --format json", check=False)
    states: dict[str, tuple[str, str]] = {}
    for line in ps.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            item = json.loads(line)
            states[item.get("Service", "?")] = (item.get("State", "?"),
                                                item.get("Health", "") or "")
    return states


async def stack_running(ctx: StepContext, *, budget: float = 120.0) -> StepResult:
    """Every service running, and healthy where it has a health check (vaultd included)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    while True:
        states = await _service_states(ctx)
        bad = {s: f"{st}/{h}" if h else st for s, (st, h) in states.items()
               if st != "running" or h not in ("", "healthy")}
        if states and not bad:
            return StepResult("stack", "ok", "running: " + ", ".join(sorted(states)))
        if loop.time() > deadline:
            raise ProvisionError(f"services not running or not healthy: {bad or 'none'}")
        await asyncio.sleep(2)


# --------------------------------------------------------------------------- updater
RELEASE_DIR = "release"  # <deploy_dir>/release: the files the updater was initialised with


def _last_json(text: str) -> dict[str, object]:
    """The JSON object ``selfmcp-updater`` prints (log lines may come first)."""
    start = text.find("{")
    try:
        data = json.loads(text[start:]) if start >= 0 else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def updater_init(ctx: StepContext) -> StepResult:
    """Put the server on the release channel at the deployed release (ADR 0106 note):
    ``selfmcp-updater init`` with the release files the installer verified. Once the
    updater has a state it keeps it (it moves on with its own guarded updates)."""
    cfg, r = ctx.cfg, ctx.remote
    rel = cfg.release
    if rel is None or "updater" not in cfg.images:
        return _ok("updater_init", False, "no signed release: the updater is not set up")
    status = await ctx.compose("exec -T updater selfmcp-updater status 2>/dev/null",
                               check=False, time_limit=120)
    state = _last_json(status.stdout)
    installed = state.get("installed")
    if status.ok and isinstance(installed, dict):
        return _ok("updater_init", False, f"updater on release {installed.get('seq')} "
                   f"({state.get('channel')})")
    folder = ctx.path(RELEASE_DIR)
    await r.run(f"install -d -m 0755 {shlex.quote(folder)}")
    files = (("release.json", rel.release_json), ("release.json.minisig", rel.signature),
             ("release.pub", rel.key))
    for name, text in files:
        await r.write_file(f"{folder}/{name}", text.encode("utf-8"), mode="0644")
    q = shlex.quote
    res = await ctx.compose(
        f"exec -T updater selfmcp-updater init --release {q(folder + '/release.json')} "
        f"--signature {q(folder + '/release.json.minisig')} "
        f"--key {q(folder + '/release.pub')} --channel {rel.channel} 2>&1",
        check=False, time_limit=120)
    out = _last_json(res.stdout)
    if not res.ok or "error" in out or not isinstance(out.get("installed"), dict):
        raise ProvisionError("the updater refused the release it was given: "
                             + (str(out.get("message") or out.get("error"))
                                if out else res.stdout[-500:]))
    return _ok("updater_init", True, f"updater on release {rel.seq} ({rel.version}, "
               f"{rel.channel})")


# --------------------------------------------------------------------------- hostname/TLS
async def server_time(r: Remote) -> int:
    out = (await r.run("date +%s", check=False, sudo=False)).stdout.strip()
    return int(out) if out.isdigit() else 0


def kept_candidate(cfg: ProvisionConfig, record: tl.HostnameRecord,
                   cands: list[tl.Candidate]) -> tl.Candidate | None:
    """The recorded hostname, when it holds a production certificate and is still a valid
    candidate. A re-run keeps it: moving a working install to an earlier candidate (and
    changing its public URL) is an explicit owner action (panel), never automatic."""
    for c in cands:
        if (c.kind == record.kind and c.name == record.name
                and record.issued.get(c.name) == tl.production_ca(cfg)):
            return c
    return None


def server_resolver(r: Remote) -> tl.Resolver:
    """Addresses the server's own resolver gives for a name (``getent ahosts``)."""

    async def resolve(name: str) -> set[str]:
        if not is_hostname(name):
            return set()
        res = await r.run(f"getent ahosts {shlex.quote(name)} | awk '{{print $1}}' | "
                          "sort -u", check=False, time_limit=30)
        out: set[str] = set()
        for word in res.stdout.split():
            try:
                out.add(str(ip_address(word)))
            except ValueError:
                continue
        return out

    return resolve


async def hostname_prepare(ctx: StepContext, resolve: tl.Resolver) -> list[str]:
    """Pick what the deploy files render before Caddy starts: the recorded hostname when it
    still works (a re-run never moves a working install), else the first candidate of the
    chain that is not paused by a rate limit; production directly when the candidate
    already holds a production certificate, else staging. Returns plain notes."""
    if not ctx.cfg.hostname_chain:
        return []
    dns_notes: list[str] = []
    if not ctx.fakevps:  # a fake VPS answers test names only through its overrides
        resolve = tl.second_opinion(resolve, server_resolver(ctx.remote), dns_notes)
    cands, notes = await tl.candidates(ctx.cfg, resolve)
    notes = dns_notes + notes
    record = tl.HostnameRecord.parse(await ctx.remote.read_file(ctx.path(tl.HOSTNAME_FILE)))
    now = tl.now_utc()
    usable = [c for c in cands if c.kind == "ip" or not record.paused(c.name, now)]
    for c in cands:
        if c not in usable:
            notes.append(f"{c.name} hit a rate limit recently; not retried before "
                         f"{record.rate_limited[c.name][:10]} + 7 days")
    kept = None if ctx.cfg.hostname_change else kept_candidate(ctx.cfg, record, cands)
    if kept is not None:
        at = cands.index(kept)
        if at:
            notes.append(f"keeping {kept.url}; switch to {cands[0].name} from the panel "
                         "(change hostname) when you want it")
        usable = [kept] + [c for c in usable if cands.index(c) > at]
    elif record.name and record.issued.get(record.name) == tl.production_ca(ctx.cfg):
        if not ctx.cfg.hostname_change:
            notes.append(f"{record.url or record.name} is no longer usable; moving to "
                         "another hostname")
        ctx.saved_site = {rel: await ctx.remote.read_file(ctx.path(rel))
                          for rel in ("caddy/Caddyfile", ".env")}
    ctx.candidates, ctx.hostname = usable, record
    ctx.since = await server_time(ctx.remote)
    _select(ctx, usable[0])
    return notes


def _select(ctx: StepContext, cand: tl.Candidate) -> None:
    stages = tl.issuers(ctx.cfg, cand)
    record = ctx.hostname or tl.HostnameRecord()
    done = record.issued.get(cand.name) == tl.production_ca(ctx.cfg)
    ctx.site, ctx.issuer = cand, (stages[-1] if done else stages[0])


async def _caddy_has_cert(ctx: StepContext, cand: tl.Candidate, ca: str) -> bool:
    name = tl.storage_name(cand.name)
    out = (await ctx.compose(
        f"exec -T caddy find /data/caddy/certificates -name {shlex.quote(name + '.crt')}",
        check=False)).stdout
    key = tl.issuer_key(ca)
    return any(f"/certificates/{key}" in line for line in out.splitlines())


async def _apply(ctx: StepContext, cand: tl.Candidate, issuer: tl.Issuer) -> None:
    """Render for (candidate, issuer); recreate what changed (URL -> app, Caddyfile ->
    Caddy restart)."""
    ctx.site, ctx.issuer = cand, issuer
    ctx.since = await server_time(ctx.remote)
    written, _ = await write_deploy_files(ctx)
    if ".env" in written:  # the public URL changed: app and worker must get it
        await ctx.compose("up -d 2>&1", time_limit=1800)
        await healthz(ctx)
    if "caddy/Caddyfile" in written:
        # A restart, not `caddy reload`: a reload keeps the certificate cache, so Caddy
        # would go on serving the staging certificate and never ask the new issuer.
        await ctx.compose("restart caddy 2>&1", time_limit=300)


async def _wait_issued(ctx: StepContext, cand: tl.Candidate, issuer: tl.Issuer) -> None:
    """Until Caddy stored a certificate from ``issuer`` for ``cand``; raises ``Fallback``
    (next candidate) or ``ProvisionError`` on the CA's refusal or after ``tls_timeout``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ctx.cfg.tls_timeout
    last: str | None = None
    while True:
        if await _caddy_has_cert(ctx, cand, issuer.ca):
            return
        logs = (await ctx.compose(f"logs --no-log-prefix --since {ctx.since} caddy 2>&1",
                                  check=False)).stdout
        obtained, error = tl.caddy_events(logs, cand.name)
        if obtained and await _caddy_has_cert(ctx, cand, issuer.ca):
            return
        if error:
            kind = tl.classify(error)
            if kind != "other":
                raise tl.Fallback(kind, f"{cand.name} ({issuer.stage}): {error[-300:]}")
            last = error
        if loop.time() > deadline:
            raise ProvisionError(f"no {issuer.stage} certificate for {cand.name} after "
                                 f"{ctx.cfg.tls_timeout:.0f}s: {(last or 'no answer')[-600:]}")
        await asyncio.sleep(2)


async def _verify_served(ctx: StepContext, cand: tl.Candidate, budget: float = 60) -> None:
    """The server serves a certificate for ``cand`` that the production trust accepts."""
    cacert = ""
    if ctx.cfg.tls_verify_root is not None:
        cacert = f"--cacert {shlex.quote(ctx.path('caddy/' + tl.VERIFY_ROOT))} "
    cmd = (f"curl -fsS -o /dev/null --max-time 10 {cacert}--connect-to ::127.0.0.1: "
           f"{shlex.quote(cand.url + '/healthz')}")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    while True:
        res = await ctx.remote.run(cmd, check=False)
        if res.ok:
            return
        if loop.time() > deadline:
            raise ProvisionError(f"{cand.url} does not serve a trusted certificate: "
                                 f"{(res.stderr or res.stdout).strip()[-400:]}")
        await asyncio.sleep(2)


async def hostname_tls(ctx: StepContext) -> StepResult:
    """Walk the chain from the prepared candidate: staging, then production, then the next
    candidate on a rate limit or a DNS/identifier refusal. Records the result."""
    if not ctx.cfg.hostname_chain:
        return StepResult("hostname_tls", "ok", f"fixed site {ctx.cfg.site_address}")
    assert ctx.candidates and ctx.hostname is not None and ctx.site is not None
    record, prod = ctx.hostname, tl.production_ca(ctx.cfg)
    before = (record.kind, record.name)
    try:
        return await _walk(ctx, record, prod, before)
    except Exception:  # ProvisionError, CommandFailed, timeouts: the old site comes back
        if ctx.saved_site:  # a failed move never leaves a working install broken
            await _restore(ctx, ctx.saved_site)
        raise


async def _restore(ctx: StepContext, saved: dict[str, bytes | None]) -> None:
    changed = []
    for rel, data in saved.items():
        if data is not None and await ctx.remote.write_file(
                ctx.path(rel), data, mode="0600" if rel == ".env" else "0644"):
            changed.append(rel)
    if ".env" in changed:
        await ctx.compose("up -d 2>&1", time_limit=1800, check=False)
    if "caddy/Caddyfile" in changed:
        await ctx.compose("restart caddy 2>&1", time_limit=300, check=False)


async def _walk(ctx: StepContext, record: tl.HostnameRecord, prod: str,
                before: tuple[str | None, str | None]) -> StepResult:
    assert ctx.candidates and ctx.site is not None
    start = ctx.candidates.index(ctx.site)
    changed = False
    notes: list[str] = []
    for cand in ctx.candidates[start:]:
        try:
            if record.issued.get(cand.name) != prod:
                for issuer in tl.issuers(ctx.cfg, cand):
                    await _apply(ctx, cand, issuer)
                    await _wait_issued(ctx, cand, issuer)
                record.issued[cand.name] = prod
                changed = True
            else:
                await _apply(ctx, cand, tl.issuers(ctx.cfg, cand)[-1])
            await _verify_served(ctx, cand)
        except tl.Fallback as exc:
            if exc.kind == "rate_limited":
                record.rate_limited[cand.name] = tl.now_utc().isoformat(timespec="seconds")
            notes.append(f"{cand.kind} {cand.name}: {exc.kind}")
            record.notes.append(str(exc)[:300])
            changed = True
            continue
        record.kind, record.name, record.url = cand.kind, cand.name, cand.url
        record.rate_limited.pop(cand.name, None)
        changed = await ctx.remote.write_file(ctx.path(tl.HOSTNAME_FILE), record.dump(),
                                              mode="0644") or changed
        changed = changed or before != (record.kind, record.name)
        tail = f" (skipped: {', '.join(notes)})" if notes else ""
        return _ok("hostname_tls", changed, f"{cand.url} [{cand.kind}]{tail}")
    await ctx.remote.write_file(ctx.path(tl.HOSTNAME_FILE), record.dump(), mode="0644")
    raise ProvisionError("no certificate for any hostname candidate: " + "; ".join(notes))


# --------------------------------------------------------------------------- vaultd role
async def vault_db_role(ctx: StepContext) -> StepResult:
    """vaultd's own Postgres role owns the ``vault_*`` tables (ADR 0049 Not-done, 0064).

    Runs after the app's migration created the tables: ``selfmcp-vaultd db-role`` with the
    stack's admin role, then vaultd is switched to its own role (``.env``) and recreated.
    The admin URL reaches the command through the environment, never its arguments."""
    if not ctx.cfg.vault:
        return StepResult("vault_db_role", "ok", "off (vault: false)")
    role = render.VAULT_ROLE
    owner = (await ctx.compose(
        "exec -T postgres psql -U selfmcp -d selfmcp -tAc "
        "\"SELECT tableowner FROM pg_tables WHERE tablename = 'vault_meta'\"",
        check=False)).stdout.strip()
    env = render.parse_env((await ctx.remote.read_file(ctx.path(".env")) or b"").decode())
    if owner == role and "SELFMCP_VAULTD_DATABASE_URL" in env:
        return StepResult("vault_db_role", "ok", f"vault tables owned by {role}")
    if not owner:
        raise ProvisionError("the vault tables do not exist; the app migration did not run")
    # The role's password goes into .env first, so db-role and vaultd read the same one.
    await write_deploy_files(ctx, vault_role=True)
    d = shlex.quote(ctx.cfg.deploy_dir)
    await ctx.remote.run(
        f"cd {d} && set -a && . ./.env && set +a && "
        "SELFMCP_VAULTD_ADMIN_DATABASE_URL=\"postgresql://selfmcp:${POSTGRES_PASSWORD}"
        "@postgres:5432/selfmcp\" docker compose run --rm --no-deps -T "
        "-e SELFMCP_VAULTD_ADMIN_DATABASE_URL vaultd db-role",
        time_limit=300)
    await ctx.compose("up -d vaultd 2>&1", time_limit=600)
    return StepResult("vault_db_role", "changed",
                      f"vault tables owned by {role}; vaultd reconnected with it")


async def owner_bootstrap(ctx: StepContext) -> StepResult:
    marker = ctx.path(".owner-bootstrap-done")
    if (await ctx.remote.run(f"test -f {marker}", check=False)).ok:
        return StepResult("owner_bootstrap", "ok", "done earlier")
    probe = await ctx.compose("exec -T app selfmcp admin bootstrap --help >/dev/null 2>&1",
                              check=False)
    if not probe.ok:
        return StepResult("owner_bootstrap", "unavailable",
                          "`selfmcp admin bootstrap` is not in this app build (WS2)")
    await ctx.compose("exec -T app selfmcp admin bootstrap "
                      "--token-file /data/secrets/owner-bootstrap.token")
    await ctx.remote.run(f"touch {marker}")
    return StepResult("owner_bootstrap", "changed", "one-time owner token in the data volume")


async def write_state(ctx: StepContext, steps: list[StepResult], version: str,
                      server_copy: dict[str, object] | None = None) -> StepResult:
    """``<deploy_dir>/install-state.json``. Under the installer it is exactly the state's
    server copy (``InstallState.server_copy()``, ADR 0061), which the daemon later pushes
    again unchanged in shape; the provisioning facts then go to ``provision.json``. Alone
    (``python -m selfmcp_installer.provision``) it is the M1 summary."""
    facts: dict[str, object] = {
        "version": version, "env": ctx.cfg.env, "url": ctx.public_url,
        "site": ctx.site.name if ctx.site else ctx.cfg.site_address,
        "steps": {s.name: s.status for s in steps}}
    if ctx.hostname is not None and ctx.hostname.kind:
        facts["hostname"] = ctx.hostname.kind
    path = ctx.path("install-state.json")
    if server_copy is None:
        if not any(s.status == "changed" for s in steps) and await ctx.remote.sha256(path):
            return StepResult("state", "ok")
        changed = await ctx.remote.write_file(path, _json(facts), mode="0600")
        return _ok("state", changed, path)
    c1 = await ctx.remote.write_file(path, _json(server_copy), mode="0600")
    c2 = await ctx.remote.write_file(ctx.path("provision.json"), _json(facts), mode="0600")
    return _ok("state", c1 or c2, path)


def _json(data: object) -> bytes:
    return (json.dumps(data, indent=2, default=str) + "\n").encode()
