"""SSH transport for provisioning (asyncssh): TOFU host keys, password then key login."""

from selfmcp_installer.ssh.client import (
    AuthFailed,
    CommandFailed,
    CommandResult,
    HostKeyChanged,
    SSHError,
    SSHSession,
    Unreachable,
    connect,
    fetch_host_key,
    offered_auth_methods,
    password_login_rejected,
)
from selfmcp_installer.ssh.keys import (
    acl_command,
    default_key_path,
    ensure_keypair,
    public_key_line,
    write_private,
)
from selfmcp_installer.ssh.known_hosts import KnownHosts

__all__ = [
    "AuthFailed",
    "CommandFailed",
    "CommandResult",
    "HostKeyChanged",
    "KnownHosts",
    "SSHError",
    "SSHSession",
    "Unreachable",
    "acl_command",
    "connect",
    "default_key_path",
    "ensure_keypair",
    "fetch_host_key",
    "offered_auth_methods",
    "password_login_rejected",
    "public_key_line",
    "write_private",
]
