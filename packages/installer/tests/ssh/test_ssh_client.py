"""SSH client against an in-process asyncssh server (no Docker, works on every OS)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import asyncssh
import pytest

from selfmcp_installer.ssh import (
    AuthFailed,
    HostKeyChanged,
    KnownHosts,
    connect,
    ensure_keypair,
    offered_auth_methods,
    password_login_rejected,
    public_key_line,
)

PASSWORD = "unit-test-password"


@dataclass
class Server:
    port: int
    host_key: asyncssh.SSHKey
    client_key: asyncssh.SSHKey
    allow_password: list[bool]
    commands: list[str]


def _make_server_class(srv: Server) -> type[asyncssh.SSHServer]:
    class _S(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return srv.allow_password[0]

        def kbdint_auth_supported(self) -> bool:
            return srv.allow_password[0]

        def validate_password(self, username: str, password: str) -> bool:
            return username == "root" and password == PASSWORD

        def public_key_auth_supported(self) -> bool:
            return True

        def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
            return username == "selfmcp" and key.public_data == srv.client_key.public_data

    return _S


@pytest.fixture
async def server(tmp_path: Path) -> AsyncIterator[Server]:
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = ensure_keypair(tmp_path / "id_ed25519")
    srv = Server(0, host_key, client_key, [True], [])

    def process(proc: asyncssh.SSHServerProcess[str]) -> None:
        srv.commands.append(proc.command or "")
        proc.stdout.write(f"ran:{proc.command}\n")
        proc.exit(0)

    acceptor = await asyncssh.create_server(
        _make_server_class(srv), "127.0.0.1", 0, server_host_keys=[host_key],
        process_factory=process)
    srv.port = acceptor.sockets[0].getsockname()[1]
    yield srv
    acceptor.close()
    await acceptor.wait_closed()


async def test_tofu_then_strict_host_key(server: Server, tmp_path: Path) -> None:
    known = KnownHosts(tmp_path / "known_hosts")
    s = await connect("127.0.0.1", server.port, "root", known_hosts=known, password=PASSWORD)
    assert s.host_fingerprint.startswith("SHA256:")
    assert known.lookup("127.0.0.1", server.port) is not None
    res = await s.run("echo hi")
    assert res.ok and "sh -c 'echo hi'" in res.stdout          # root: no sudo
    await s.close()
    # a different host key on the same host:port is refused before auth
    known.path.write_text(f"[127.0.0.1]:{server.port} "
                          + asyncssh.generate_private_key("ssh-ed25519")
                          .export_public_key().decode().split(maxsplit=2)[0] + " "
                          + asyncssh.generate_private_key("ssh-ed25519")
                          .export_public_key().decode().split()[1] + "\n")
    with pytest.raises(HostKeyChanged):
        await connect("127.0.0.1", server.port, "root", known_hosts=known, password=PASSWORD)
    assert known.forget("127.0.0.1", server.port)
    s2 = await connect("127.0.0.1", server.port, "root", known_hosts=known, password=PASSWORD)
    await s2.close()


async def test_key_login_uses_sudo_for_admin(server: Server, tmp_path: Path) -> None:
    known = KnownHosts(tmp_path / "kh")
    async with await connect("127.0.0.1", server.port, "selfmcp", known_hosts=known,
                             client_key=server.client_key) as s:
        res = await s.run("id -u")
        assert "sudo -n -- sh -c 'id -u'" in res.stdout


async def test_wrong_credentials(server: Server, tmp_path: Path) -> None:
    known = KnownHosts(tmp_path / "kh")
    with pytest.raises(AuthFailed):
        await connect("127.0.0.1", server.port, "root", known_hosts=known, password="wrong")
    with pytest.raises(AuthFailed):  # key not authorized for root
        await connect("127.0.0.1", server.port, "root", known_hosts=known,
                      client_key=server.client_key)
    with pytest.raises(ValueError):
        await connect("127.0.0.1", server.port, "root", known_hosts=known)


async def test_password_login_rejected_asks_the_live_server(server: Server,
                                                            tmp_path: Path) -> None:
    known = KnownHosts(tmp_path / "kh")
    with pytest.raises(HostKeyChanged):  # never probe an unverified host
        await password_login_rejected("127.0.0.1", server.port, "selfmcp", known_hosts=known)
    s = await connect("127.0.0.1", server.port, "root", known_hosts=known, password=PASSWORD)
    assert s.host_key_first_seen
    await s.close()
    methods = await offered_auth_methods("127.0.0.1", server.port, "selfmcp",
                                         known_hosts=known)
    assert {"password", "publickey"} <= methods
    # the probe sends no credential: a non-root user is enough, no password needed
    assert not await password_login_rejected("127.0.0.1", server.port, "selfmcp",
                                             known_hosts=known)
    server.allow_password[0] = False
    assert await password_login_rejected("127.0.0.1", server.port, "selfmcp",
                                         known_hosts=known)
    assert await password_login_rejected("127.0.0.1", server.port, "nobody-x1",
                                         known_hosts=known)
    again = await connect("127.0.0.1", server.port, "selfmcp", known_hosts=known,
                          client_key=server.client_key)
    assert not again.host_key_first_seen
    await again.close()


def test_keypair_is_created_once_and_private(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "selfmcp_ed25519"
    key = ensure_keypair(path)
    assert path.with_name("selfmcp_ed25519.pub").exists()
    assert public_key_line(key).startswith("ssh-ed25519 ")
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    again = ensure_keypair(path)
    assert again.public_data == key.public_data


def test_write_private_never_world_readable(tmp_path: Path) -> None:
    from selfmcp_installer.ssh.keys import write_private

    target = tmp_path / "secret"
    target.write_bytes(b"stale")  # leftover from a crashed run is replaced
    old = os.umask(0)
    try:
        write_private(target, b"fresh")
    finally:
        os.umask(old)
    assert target.read_bytes() == b"fresh"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_known_hosts_patterns(tmp_path: Path) -> None:
    known = KnownHosts(tmp_path / "kh")
    key = asyncssh.generate_private_key("ssh-ed25519")
    known.record("192.0.2.1", 22, key)
    known.record("192.0.2.1", 2222, key)
    lines = (tmp_path / "kh").read_text().splitlines()
    assert lines[0].startswith("192.0.2.1 ssh-ed25519 ")
    assert lines[1].startswith("[192.0.2.1]:2222 ssh-ed25519 ")
    assert known.asyncssh_known_hosts("192.0.2.9", 22) is None
    assert not known.forget("192.0.2.9", 22)


# ---------------------------------------------------------------- M5 (ADR 0064)
@pytest.mark.m5
def test_windows_key_acl_runs_before_any_key_byte(tmp_path: Path) -> None:
    """The Windows order, on any host: empty file -> icacls owner-only -> data."""
    from selfmcp_installer.ssh import acl_command, write_private

    calls: list[tuple[list[str], int]] = []

    def run(argv: list[str]) -> None:
        calls.append((argv, Path(argv[1]).stat().st_size))

    target = tmp_path / "selfmcp_ed25519.tmp"
    write_private(target, b"private", windows=True, run=run, user="owner")
    assert calls == [(acl_command(target, "owner"), 0)]  # still empty when the ACL is set
    assert calls[0][0][2:] == ["/inheritance:r", "/grant:r", "owner:F"]
    assert target.read_bytes() == b"private"


@pytest.mark.m5
def test_ensure_keypair_windows_path(tmp_path: Path) -> None:
    from pathlib import PureWindowsPath

    from selfmcp_installer.ssh import default_key_path

    seen: list[list[str]] = []
    key = ensure_keypair(tmp_path / "w" / "selfmcp_ed25519", windows=True,
                         run=lambda argv: seen.append(argv))
    assert seen and seen[0][0] == "icacls" and seen[0][1].endswith("selfmcp_ed25519.tmp")
    assert key.public_data == ensure_keypair(tmp_path / "w" / "selfmcp_ed25519").public_data
    win = default_key_path(PureWindowsPath(r"C:\Users\owner"))  # type: ignore[arg-type]
    assert str(win) == r"C:\Users\owner\.ssh\selfmcp_ed25519"


@pytest.mark.m5
async def test_fetch_host_key_before_auth(server: Server) -> None:
    from selfmcp_installer.ssh import Unreachable, fetch_host_key

    key = await fetch_host_key("127.0.0.1", server.port)
    assert key.public_data == server.host_key.public_data
    with pytest.raises(Unreachable):
        await fetch_host_key("127.0.0.1", 1, budget=3)
