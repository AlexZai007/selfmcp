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
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from selfmcp_installer.provision import render
from selfmcp_installer.provision.config import ProvisionConfig
from selfmcp_installer.provision.report import (
    FAKEVPS_SKIPS,
    NeedsUser,
    ProvisionError,
    StepResult,
)
from selfmcp_installer.ssh.client import CommandFailed, CommandResult

MIN_MEM_BYTES = int(1.8 * 1024**3)
WARN_DISK_KB = 20 * 1024 * 1024
APT = ("DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -y -q "
       "-o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef "
       "-o Dpkg::Options::=--force-confold")
SSHD_DROPIN = "/etc/ssh/sshd_config.d/00-selfmcp.conf"
REVERT_UNIT = "selfmcp-sshd-revert"
UPLOAD_DIR = "/var/tmp/selfmcp-upload"  # noqa: S108 - path on the server
BASE_PACKAGES = ("ca-certificates", "curl", "gnupg", "ufw")
EXPECTED_SSHD = {
    "passwordauthentication": "no",
    "kbdinteractiveauthentication": "no",
    "permitrootlogin": "without-password",  # sshd -T spelling of prohibit-password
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
# Laptop-side TCP probe: (port) -> reachable
PortProbe = Callable[[int], Awaitable[bool]]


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
    if os_id != "ubuntu" or version != "24.04":
        raise ProvisionError(f"need Ubuntu 24.04, found {os_id} {version}")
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


async def docker(ctx: StepContext) -> StepResult:
    r = ctx.remote
    if (await r.run("docker compose version >/dev/null 2>&1 && "
                    "systemctl is-active --quiet docker", check=False)).ok:
        return StepResult("docker", "ok", "already installed")
    if (await r.run("command -v dockerd", check=False)).ok:
        await r.run("systemctl enable --now docker containerd")
        return StepResult("docker", "changed", "started")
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
    return StepResult("docker", "changed", f"installed from {source}")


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
    wrong = {k: eff.get(k) for k, v in EXPECTED_SSHD.items() if eff.get(k) != v}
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
async def provider_probe(ctx: StepContext, probe: PortProbe) -> StepResult:
    """Ports 80/443 reachable from the laptop? (O11) Uses a throwaway responder when free."""
    if s := ctx.skip("provider_probe", "no provider firewall in front of a container"):
        return s
    r = ctx.remote
    listening = (await r.run("ss -Hltn '( sport = :80 or sport = :443 )'", check=False)).stdout
    responder = False
    if not listening.strip():
        code = ("import socket,threading,time\n"
                "def s(p):\n"
                " k=socket.socket();k.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
                " k.bind(('',p));k.listen()\n"
                " while True: k.accept()[0].close()\n"
                "[threading.Thread(target=s,args=(p,),daemon=True).start() for p in (80,443)]\n"
                "time.sleep(90)\n")
        await r.run("systemctl stop selfmcp-port-probe 2>/dev/null; "
                    "systemd-run --quiet --unit=selfmcp-port-probe python3 -c "
                    + shlex.quote(code), check=False)
        responder = True
        await asyncio.sleep(1.5)
    try:
        bad = [p for p in (80, 443) if not await probe(p)]
    finally:
        if responder:
            await r.run("systemctl stop selfmcp-port-probe", check=False)
    if bad:
        raise NeedsUser("open ports 80 and 443 in your provider's firewall, then resume")
    return StepResult("provider_probe", "ok", "80 and 443 reachable from this computer")


# --------------------------------------------------------------------------- deploy files
async def deploy_files(ctx: StepContext) -> StepResult:
    r, cfg = ctx.remote, ctx.cfg
    changed = False
    await r.run(f"install -d -m 0755 {shlex.quote(cfg.deploy_dir)} "
                f"{shlex.quote(ctx.path('caddy'))} {shlex.quote(ctx.path('images'))}")
    existing = render.parse_env((await r.read_file(ctx.path(".env")) or b"").decode())
    files: list[tuple[str, bytes, str]] = [
        ("compose.yaml", ctx.bundle("compose.yaml"), "0644"),
        ("app-start.sh", ctx.bundle("app-start.sh"), "0644"),
        ("local-bootstrap.sh", ctx.bundle("local-bootstrap.sh"), "0644"),
        ("caddy/Caddyfile", render.render_caddyfile(
            ctx.bundle("Caddyfile.tmpl").decode(), cfg).encode(), "0644"),
        (".env", render.render_compose_env(cfg, existing).encode(), "0600"),
        ("app.env", render.render_app_env(cfg).encode(), "0600"),
    ]
    if cfg.acme_root:
        files.append(("caddy/acme-root.pem", unix_text(cfg.acme_root.read_bytes()), "0644"))
    for name, src in sorted(cfg.overlay.items()):
        files.append((f"overlay/{name}", overlay_bytes(src.read_bytes()), "0644"))
    override = render.render_compose_override(cfg)
    if override:
        files.append(("compose.override.yaml", override.encode(), "0644"))
    elif (await r.run(f"test -e {ctx.path('compose.override.yaml')}", check=False)).ok:
        await r.run(f"rm -f {ctx.path('compose.override.yaml')}")
        changed = True
    written = []
    for rel, data, mode in files:
        if await r.write_file(ctx.path(rel), data, mode=mode):
            written.append(rel)
    changed = changed or bool(written)
    return _ok("deploy_files", changed, ("wrote " + ", ".join(written)) if written else "")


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
    return _ok("compose_up", changed)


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
    ps = await ctx.compose("ps --format json", check=False)
    states = {}
    for line in ps.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            item = json.loads(line)
            states[item.get("Service", "?")] = item.get("State", "?")
    down = [s for s, st in states.items() if st != "running"]
    if down:
        raise ProvisionError(f"services not running: {down}")
    return StepResult("healthz", "ok", "app healthy; running: " + ", ".join(sorted(states)))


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


async def write_state(ctx: StepContext, steps: list[StepResult], version: str) -> StepResult:
    path = ctx.path("install-state.json")
    if not any(s.status == "changed" for s in steps) and await ctx.remote.sha256(path):
        return StepResult("state", "ok")
    state = {
        "version": version, "env": ctx.cfg.env, "site": ctx.cfg.site_address,
        "steps": {s.name: s.status for s in steps},
    }
    await ctx.remote.write_file(path, (json.dumps(state, indent=2) + "\n").encode(),
                                mode="0600")
    return StepResult("state", "changed", path)
