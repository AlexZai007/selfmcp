# selfmcp_installer.ssh

Purpose: SSH transport for provisioning (ARCHITECTURE §13.4), on `asyncssh`.

Interface:
- `connect(host, port, user, known_hosts=, password=|client_key=) -> SSHSession`:
  exactly one auth method; no agent, no `~/.ssh/config`, so runs are reproducible.
- `SSHSession.run(cmd, check=, sudo=, input=, time_limit=)`: non-root users go through
  `sudo -n`; `write_file()` (atomic, returns False when identical), `sha256()`,
  `read_file()`, `upload()` (SFTP), `close()`.
- `fetch_host_key(host, port)`: the server key before any authentication (TOFU screen);
  `Unreachable` when there is no SSH server.
- `KnownHosts`: trust on first use, strict afterwards (`HostKeyChanged`); `forget()` backs
  `--reset-host-key`.
- `ensure_keypair(path)`, `default_key_path(home)` (`~/.ssh/selfmcp_ed25519`): ed25519,
  created owner-only before the key is written (`write_private`: O_EXCL 0600, or on
  Windows empty file -> `acl_command` (icacls owner-only) -> data; `windows=`/`run=`
  make that order testable on any OS).
- `offered_auth_methods(...)`, `password_login_rejected(host, port, user)`: ask the
  *running* sshd which methods it offers a user (no credential sent); the hardening check.
- Errors: `AuthFailed`, `HostKeyChanged`, `CommandFailed`, `Unreachable` (all `SSHError`).

Test: `uv run pytest packages/installer/tests/ssh -q` (in-process asyncssh server; any OS).
