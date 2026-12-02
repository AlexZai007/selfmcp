"""Local SSH key pair for the provisioned server (ARCHITECTURE §13.4).

The private key is created owner-only before any key byte is written: ``O_EXCL`` with
mode 0600 on POSIX, an owner-only ACL (``icacls``) on the still-empty file on Windows.
An existing key is reused, never replaced.
"""

from __future__ import annotations

import getpass
import os
import subprocess
from pathlib import Path

import asyncssh

KEY_COMMENT = "selfmcp-installer"


def ensure_keypair(path: Path, *, comment: str = KEY_COMMENT) -> asyncssh.SSHKey:
    """Return the key at ``path``; create an ed25519 pair (``path`` + ``.pub``) if missing."""
    if path.exists():
        return asyncssh.read_private_key(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519", comment=comment)
    tmp = path.with_name(path.name + ".tmp")
    write_private(tmp, key.export_private_key())
    os.replace(tmp, path)
    pub = path.with_name(path.name + ".pub")
    pub.write_bytes(key.export_public_key())
    return key


def public_key_line(key: asyncssh.SSHKey) -> str:
    """One ``authorized_keys`` line (no trailing newline)."""
    return key.export_public_key().decode("ascii").strip()


def write_private(path: Path, data: bytes) -> None:
    """Create ``path`` owner-only *before* writing ``data`` (no world-readable window).

    A leftover file at ``path`` (e.g. a ``.tmp`` from a crashed run) is replaced.
    """
    path.unlink(missing_ok=True)
    if os.name == "nt":  # pragma: no cover - exercised on Windows CI only
        path.touch(exist_ok=False)
        user = os.environ.get("USERNAME") or getpass.getuser()
        subprocess.run(  # noqa: S603 - fixed program, no shell
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],  # noqa: S607
            check=True, capture_output=True)
        with path.open("r+b") as fh:
            fh.write(data)
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
