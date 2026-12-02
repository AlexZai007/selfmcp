"""SSH transport for provisioning (asyncssh): TOFU host keys, password then key login."""

from selfmcp_installer.ssh.client import (
    AuthFailed,
    CommandFailed,
    CommandResult,
    HostKeyChanged,
    SSHError,
    SSHSession,
    connect,
    offered_auth_methods,
    password_login_rejected,
)
from selfmcp_installer.ssh.keys import ensure_keypair, public_key_line
from selfmcp_installer.ssh.known_hosts import KnownHosts

__all__ = [
    "AuthFailed",
    "CommandFailed",
    "CommandResult",
    "HostKeyChanged",
    "KnownHosts",
    "SSHError",
    "SSHSession",
    "connect",
    "ensure_keypair",
    "offered_auth_methods",
    "password_login_rejected",
    "public_key_line",
]
