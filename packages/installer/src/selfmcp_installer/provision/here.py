"""Install on the server itself (``start --here``, ADR 0107).

The installer runs on the VPS. Provisioning stays the SSH code path of §13.4: it logs in
to this machine's own sshd on 127.0.0.1 with the installer key, so the hardening checks
(a fresh key login after the sshd restart and after ufw, the running sshd asked which
auth methods it offers) prove exactly what they prove from a laptop. Only the very first
step differs: instead of a password or a provider key, ``bootstrap`` runs the server
preflight and creates the admin user with the installer key through a local shell (the
installer already runs as root here, or with passwordless sudo).

``gather`` reads the facts the terminal flow and ``start --here`` check before anything
changes: Linux, root or sudo, Docker present, the public IP, the sshd port and whether
the person logging in has an SSH key of their own (password login is switched off by the
install, so without one they would be locked out).
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import ipaddress
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from selfmcp_installer.provision import steps as st
from selfmcp_installer.provision.config import ProvisionConfig
from selfmcp_installer.ssh.client import CommandFailed, CommandResult, ShellOps

LOOPBACK = "127.0.0.1"
HOST_KEY_GLOB = "ssh_host_*_key.pub"
SSH_DIR = Path("/etc/ssh")
# Any address works: connect() on a UDP socket sends nothing, it only asks the routing
# table which local address would be used to reach the internet.
ROUTE_PROBE = ("192.0.2.1", 9)  # TEST-NET-1 (RFC 5737): never contacted
# Addresses a machine behind NAT has (RFC 1918, carrier-grade NAT, loopback, link-local,
# IPv6 unique-local): the public IP must then come from the provider's panel.
_LOCAL_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "fc00::/7", "fe80::/10", "::1/128"))


class LocalShell(ShellOps):
    """``steps.Remote`` on this machine: ``sh -c`` (``sudo -n`` when not root)."""

    def __init__(self, *, root: bool | None = None) -> None:
        self.root = is_root() if root is None else root
        self.user = "root" if self.root else getpass.getuser()
        self.use_sudo = not self.root

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900
                  ) -> CommandResult:
        use = self.use_sudo if sudo is None else (sudo and not self.root)
        argv = (["sudo", "-n", "--", "sh", "-c", command] if use else ["sh", "-c", command])
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(input), timeout=time_limit)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            out, err, code = b"", b"timed out", 124
        else:
            code = proc.returncode if proc.returncode is not None else -1
        result = CommandResult(command=command, exit_status=code,
                               stdout=out.decode("utf-8", "replace"),
                               stderr=err.decode("utf-8", "replace"))
        if check and not result.ok:
            raise CommandFailed(result)
        return result

    async def upload(self, local: Path, remote: str) -> None:
        await self.run(f"cp {shlex.quote(str(local))} {shlex.quote(remote)}")


def is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


async def bootstrap(cfg: ProvisionConfig, pubkey: str, shell: ShellOps | None = None) -> None:
    """The first login of the remote path, done locally: server preflight (Ubuntu, RAM,
    CPU) and the admin user with the installer key. Raises ``ProvisionError``."""
    sh = shell or LocalShell()
    ctx = st.StepContext(cfg, sh, await st.detect_container(sh))  # type: ignore[arg-type]
    await st.preflight(ctx)
    await st.admin_user(ctx, pubkey)


# --------------------------------------------------------------------------- facts
def key_words(line: str) -> tuple[str, str] | None:
    """(algorithm, base64) of an authorized_keys / .pub / known_hosts line."""
    words = line.split()
    for i, w in enumerate(words[:-1]):
        if re.match(r"^(ssh-|ecdsa-|sk-)", w):
            return w, words[i + 1]
    return None


def own_host_keys(ssh_dir: Path = SSH_DIR) -> set[tuple[str, str]]:
    """This machine's SSH host keys (public halves, world-readable)."""
    out: set[tuple[str, str]] = set()
    for pub in sorted(ssh_dir.glob(HOST_KEY_GLOB)):
        with contextlib.suppress(OSError):
            k = key_words(pub.read_text("utf-8"))
            if k:
                out.add(k)
    return out


def detect_public_ip() -> str | None:
    """The address this machine uses to reach the internet (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(ROUTE_PROBE)
            addr = str(s.getsockname()[0])
    except OSError:
        return None
    return None if addr.startswith("0.") else addr


def is_private(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    return any(ip.version == n.version and ip in n for n in _LOCAL_NETS)


def sshd_port(run: object = subprocess.run) -> int:
    """The first port the running sshd's config names (``sshd -T`` needs root)."""
    try:
        got = run(["sshd", "-T"], capture_output=True, text=True,  # type: ignore[operator]
                  timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return 22
    for line in (got.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "port" and parts[1].isdigit():
            return int(parts[1])
    return 22


def login_user() -> str:
    """Who logs in to this server: the user who ran ``sudo``, else the current one."""
    return os.environ.get("SUDO_USER") or getpass.getuser()


def user_home(user: str) -> Path:
    try:
        import pwd

        return Path(pwd.getpwnam(user).pw_dir)
    except (ImportError, KeyError):
        return Path.home()


def owner_keys(home: Path, installer_pub: str | None = None) -> int:
    """SSH keys in ``home/.ssh/authorized_keys``, not counting the installer's own."""
    try:
        text = (home / ".ssh" / "authorized_keys").read_text("utf-8")
    except OSError:
        return 0
    mine = key_words(installer_pub) if installer_pub else None
    n = 0
    for line in text.splitlines():
        k = key_words(line)
        if k and not line.lstrip().startswith("#") and k != mine:
            n += 1
    return n


def check_public_key(line: str) -> str:
    """One OpenSSH public key line, checked; raises ``ValueError``."""
    import asyncssh

    line = line.strip()
    if "PRIVATE KEY" in line:
        raise ValueError("that is a private key; paste the line from the .pub file")
    try:
        asyncssh.import_public_key(line)
    except (asyncssh.KeyImportError, ValueError):
        raise ValueError("not an SSH public key (it starts with ssh-ed25519, ssh-rsa or "
                         "ecdsa-...)") from None
    return line


def add_owner_key(line: str, user: str | None = None, home: Path | None = None) -> Path:
    """Append the owner's public key to ``user``'s authorized_keys (never removes one)."""
    user = user or login_user()
    home = home or user_home(user)
    ssh = home / ".ssh"
    ak = ssh / "authorized_keys"
    ssh.mkdir(mode=0o700, exist_ok=True)
    current = ak.read_text("utf-8") if ak.exists() else ""
    if key_words(line) not in {key_words(x) for x in current.splitlines()}:
        with ak.open("a", encoding="utf-8") as fh:
            if current and not current.endswith("\n"):
                fh.write("\n")
            fh.write(line.strip() + "\n")
    ak.chmod(0o600)
    with contextlib.suppress(ImportError, KeyError, PermissionError):
        import pwd

        pw = pwd.getpwnam(user)
        os.chown(ssh, pw.pw_uid, pw.pw_gid)
        os.chown(ak, pw.pw_uid, pw.pw_gid)
    return ak


def _sudo_ok() -> bool:
    sudo = shutil.which("sudo")
    if sudo is None:
        return False
    try:
        return subprocess.run([sudo, "-n", "true"], capture_output=True,  # noqa: S603
                              timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _os_name() -> str:
    try:
        text = Path("/etc/os-release").read_text("utf-8")
    except OSError:
        return "Linux"
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', text, flags=re.M)
    return m.group(1) if m else "Linux"


@dataclass(frozen=True)
class HereFacts:
    """What ``start --here`` checks before anything changes."""

    linux: bool
    os_name: str = ""
    root: bool = False
    sudo: bool = False  # passwordless sudo (when not root)
    docker: bool = False
    public_ip: str | None = None
    ssh_port: int = 22
    login_user: str = "root"
    owner_keys: int = 0

    @property
    def admin(self) -> bool:
        return self.root or self.sudo

    @property
    def private_ip(self) -> bool:
        return self.public_ip is None or is_private(self.public_ip)

    def problem(self) -> str | None:
        """A reason this machine cannot be the server, or None."""
        if not self.linux:
            return ("this computer is not a Linux server. Choose \"On a server I connect "
                    "to over SSH\" to install on your VPS from here, or run the installer "
                    "on the VPS itself")
        if not self.admin:
            return ("the installer needs root on this server: run it as root (sudo -i, "
                    "then the same command) or give this user passwordless sudo")
        return None


def gather(installer_pub: str | None = None) -> HereFacts:
    if not sys.platform.startswith("linux"):
        return HereFacts(linux=False)
    root = is_root()
    user = login_user()
    return HereFacts(
        linux=True, os_name=_os_name(), root=root, sudo=not root and _sudo_ok(),
        docker=shutil.which("docker") is not None, public_ip=detect_public_ip(),
        ssh_port=sshd_port() if root else 22, login_user=user,
        owner_keys=owner_keys(user_home(user), installer_pub))
