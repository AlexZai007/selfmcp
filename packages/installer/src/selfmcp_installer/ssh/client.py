"""asyncssh wrapper used by the provisioner.

* Host keys: trust on first use, strict afterwards (``KnownHosts``).
* Auth is explicit: either a password (no keys, no agent) or one private key (no
  agent, no ``~/.ssh/config``), so runs are reproducible on any laptop.
* Commands run through ``sudo -n`` for non-root users; output is bytes-safe.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncssh

from selfmcp_installer.ssh.known_hosts import KnownHosts


class SSHError(Exception):
    pass


class HostKeyChanged(SSHError):
    """The server presented a different host key than the one recorded."""


class AuthFailed(SSHError):
    pass


@dataclass(frozen=True)
class CommandResult:
    command: str
    exit_status: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_status == 0


class CommandFailed(SSHError):
    def __init__(self, result: CommandResult) -> None:
        tail = (result.stderr or result.stdout).strip()[-800:]
        super().__init__(f"command failed ({result.exit_status}): {result.command}\n{tail}")
        self.result = result


class ShellOps:
    """File helpers over ``run`` (shared by ``SSHSession`` and the on-server
    ``provision.here.LocalShell``)."""

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900
                  ) -> CommandResult:  # pragma: no cover - implemented by subclasses
        raise NotImplementedError

    async def sha256(self, path: str) -> str | None:
        res = await self.run(f"sha256sum {shlex.quote(path)} 2>/dev/null", check=False)
        return res.stdout.split()[0] if res.ok and res.stdout else None

    async def read_file(self, path: str) -> bytes | None:
        res = await self.run(f"test -f {shlex.quote(path)} && base64 -w0 {shlex.quote(path)}",
                             check=False)
        if not res.ok:
            return None
        return base64.b64decode(res.stdout.strip() or b"")

    async def write_file(self, path: str, data: bytes, *, mode: str = "0644",
                         owner: str = "root:root") -> bool:
        """Install ``data`` at ``path`` atomically. Returns False when already identical."""
        if await self.sha256(path) == hashlib.sha256(data).hexdigest():
            return False
        q = shlex.quote(path)
        user, _, group = owner.partition(":")
        await self.run(
            f"set -e; d=$(dirname {q}); mkdir -p \"$d\"; t=$(mktemp \"$d/.selfmcp.XXXXXX\");"
            f" cat > \"$t\"; chmod {mode} \"$t\"; chown {shlex.quote(user)}:"
            f"{shlex.quote(group or user)} \"$t\"; mv -f \"$t\" {q}",
            input=data)
        return True


class SSHSession(ShellOps):
    def __init__(self, conn: asyncssh.SSHClientConnection, *, user: str,
                 host_fingerprint: str, host_key_first_seen: bool = False) -> None:
        self._conn = conn
        self.user = user
        self.host_fingerprint = host_fingerprint
        # True when this connection recorded the host key (trust on first use).
        self.host_key_first_seen = host_key_first_seen
        self.use_sudo = user != "root"

    def _wrap(self, command: str, sudo: bool | None) -> str:
        if sudo if sudo is not None else self.use_sudo:
            return f"sudo -n -- sh -c {shlex.quote(command)}"
        return f"sh -c {shlex.quote(command)}"

    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900) -> CommandResult:
        full = self._wrap(command, sudo)
        proc = await self._conn.run(full, input=input, encoding=None, check=False,
                                    timeout=time_limit)
        result = CommandResult(command=command,
                               exit_status=proc.exit_status if proc.exit_status is not None else -1,
                               stdout=_text(proc.stdout), stderr=_text(proc.stderr))
        if check and not result.ok:
            raise CommandFailed(result)
        return result

    async def upload(self, local: Path, remote: str) -> None:
        """Copy a (large) local file to a path the login user can write."""
        async with self._conn.start_sftp_client() as sftp:
            await sftp.put(str(local), remote)

    async def close(self) -> None:
        self._conn.close()
        await self._conn.wait_closed()

    async def __aenter__(self) -> SSHSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _base_options(known: KnownHosts, host: str, port: int) -> dict[str, Any]:
    return {
        "port": port,
        "known_hosts": known.asyncssh_known_hosts(host, port),
        "agent_path": None,
        "config": [],
        "connect_timeout": 20,
        "keepalive_interval": 30,
    }


async def connect(host: str, port: int, user: str, *, known_hosts: KnownHosts,
                  password: str | None = None, client_key: asyncssh.SSHKey | None = None,
                  ) -> SSHSession:
    """Open a session with exactly one method: ``client_key`` if given, else ``password``."""
    if client_key is None and password is None:
        raise ValueError("need a password or a client key")
    opts = _base_options(known_hosts, host, port)
    if client_key is not None:
        opts.update(client_keys=[client_key], password=None, preferred_auth="publickey")
    else:
        opts.update(client_keys=None, password=password,
                    preferred_auth="password,keyboard-interactive")
    try:
        conn = await asyncssh.connect(host, username=user, **opts)
    except asyncssh.HostKeyNotVerifiable as exc:
        raise HostKeyChanged(
            f"host key for {host}:{port} changed; if the server was reinstalled, "
            "rerun with --reset-host-key") from exc
    except asyncssh.PermissionDenied as exc:
        raise AuthFailed(f"{user}@{host}:{port}: {exc.reason}") from exc
    server_key = conn.get_server_host_key()
    first_seen = known_hosts.lookup(host, port) is None
    fingerprint = known_hosts.record(host, port, server_key) if server_key else "unknown"
    return SSHSession(conn, user=user, host_fingerprint=fingerprint,
                      host_key_first_seen=first_seen and server_key is not None)


class Unreachable(SSHError):
    """No TCP connection / SSH handshake with the server."""


async def fetch_host_key(host: str, port: int, *, budget: float = 20) -> asyncssh.SSHKey:
    """The server's host key, before any authentication (TOFU screen, ARCH §13.3 S20).
    Record it with ``KnownHosts.record`` *before* sending the password, so the password
    goes only to the key the owner saw."""
    try:
        key = await asyncio.wait_for(
            asyncssh.get_server_host_key(host, port, config=[]), timeout=budget)
    except (OSError, TimeoutError, asyncssh.Error) as exc:
        raise Unreachable(f"{host}:{port}: {type(exc).__name__}: {exc}") from exc
    if key is None:  # pragma: no cover - asyncssh returns None only without host key algs
        raise Unreachable(f"{host}:{port}: the server presented no host key")
    return key


PASSWORD_METHODS = frozenset({"password", "keyboard-interactive"})


async def offered_auth_methods(host: str, port: int, user: str, *,
                               known_hosts: KnownHosts) -> set[str]:
    """Auth methods the *running* sshd offers to ``user`` (no credential is sent).

    Asks the live daemon, not the config files, so a drop-in that was written but never
    loaded (restart cut off) is caught. Host key is verified like any other connection.
    """
    known = known_hosts.asyncssh_known_hosts(host, port)
    if known is None:
        raise HostKeyChanged(f"no recorded host key for {host}:{port}; connect first")
    options = asyncssh.SSHClientConnectionOptions(
        port=port, username=user, known_hosts=known, agent_path=None, config=[],
        client_keys=None, password=None, connect_timeout=20)
    try:
        methods = await asyncssh.get_server_auth_methods(host, port, user, options=options)
    except asyncssh.HostKeyNotVerifiable as exc:
        raise HostKeyChanged(f"host key for {host}:{port} changed") from exc
    return set(methods)


async def password_login_rejected(host: str, port: int, user: str, *,
                                  known_hosts: KnownHosts) -> bool:
    """True when the running sshd offers ``user`` neither ``password`` nor
    ``keyboard-interactive`` (hardening check, ARCH §13.4 O10).

    Probe a non-root user: ``PermitRootLogin prohibit-password`` refuses root passwords even
    while password auth is still on for everyone else, so root proves nothing.
    """
    methods = await offered_auth_methods(host, port, user, known_hosts=known_hosts)
    return not (methods & PASSWORD_METHODS)
