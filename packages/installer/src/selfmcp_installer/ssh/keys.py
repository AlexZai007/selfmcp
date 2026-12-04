"""Local SSH key pair for the provisioned server (ARCHITECTURE §13.4).

The private key is created owner-only before any key byte is written: ``O_EXCL`` with
mode 0600 on POSIX, an owner-only ACL (``icacls``) on the still-empty file on Windows.
An existing key is reused, never replaced.
"""

from __future__ import annotations

import getpass
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import asyncssh

KEY_COMMENT = "selfmcp-installer"


def default_key_path(home: Path) -> Path:
    """``~/.ssh/selfmcp_ed25519`` under the given home (``HOME`` / ``USERPROFILE``)."""
    return home / ".ssh" / "selfmcp_ed25519"


def ensure_keypair(path: Path, *, comment: str = KEY_COMMENT, windows: bool | None = None,
                   run: Runner | None = None) -> asyncssh.SSHKey:
    """Return the key at ``path``; create an ed25519 pair (``path`` + ``.pub``) if missing."""
    if path.exists():
        return asyncssh.read_private_key(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519", comment=comment)
    tmp = path.with_name(path.name + ".tmp")
    write_private(tmp, key.export_private_key(), windows=windows,
                  run=run or _run_checked)
    os.replace(tmp, path)
    pub = path.with_name(path.name + ".pub")
    pub.write_bytes(key.export_public_key())
    return key


def public_key_line(key: asyncssh.SSHKey) -> str:
    """One ``authorized_keys`` line (no trailing newline)."""
    return key.export_public_key().decode("ascii").strip()


def acl_command(path: Path, user: str) -> list[str]:
    """Owner-only ACL for one file on Windows (ARCH §13.4): drop inherited entries, grant
    full control to the user only."""
    return ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"]


Runner = Callable[[list[str]], object]


def _run_checked(argv: list[str]) -> object:
    return subprocess.run(argv, check=True, capture_output=True)  # noqa: S603


def write_private(path: Path, data: bytes, *, windows: bool | None = None,
                  run: Runner = _run_checked, user: str | None = None) -> None:
    """Create ``path`` owner-only *before* writing ``data`` (no world-readable window).

    ``windows`` (default: this OS) picks the mechanism, so the Windows order (empty file ->
    ``icacls`` -> data) is tested on any host with a fake ``run``. A leftover file at
    ``path`` (a ``.tmp`` of the installer's own key from a crashed run) is replaced; this is
    the installer's key material, never user data (allow-listed by the trash lint).
    """
    if windows is None:
        windows = os.name == "nt"
    path.unlink(missing_ok=True)
    if windows:
        path.touch(exist_ok=False)
        who = user or os.environ.get("USERNAME") or getpass.getuser()
        run(acl_command(path, who))
        with path.open("r+b") as fh:
            fh.write(data)
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
