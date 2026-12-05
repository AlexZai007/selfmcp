"""What the client rewrite needs from the computer, behind small seams (ARCH §13.8, §13.9).

- ``CommandRunner``: runs a client CLI (``claude mcp add``, ``codex mcp login``) with an
  argv list, never a shell.
- ``ProcessProbe``: "is this client running?" (``psutil``), so a config file is edited only
  after the client is closed.
- ``atomic_write``: the one way a client config is rewritten (temp file in the same folder,
  then ``os.replace``); the file's mode is kept.
- ``private_dir`` / ``write_private_file``: owner-only folders and files (``chmod 700`` /
  ``600`` on macOS, an ``icacls`` owner-only ACL on Windows).

Every function takes the OS name instead of reading ``os.name``, so the Windows branch
runs in tests on macOS and Linux (the fake runner records the ``icacls`` call).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from selfmcp_installer.contracts.types import ClientId, OsName


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class CommandRunner(Protocol):
    def which(self, program: str) -> str | None: ...

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> CommandResult: ...


class SubprocessRunner:
    """The real runner: argv only (no shell), UTF-8 output, a timeout."""

    def which(self, program: str) -> str | None:
        return shutil.which(program)

    def run(self, argv: Sequence[str], *, timeout: float = 120.0) -> CommandResult:
        try:
            p = subprocess.run(  # noqa: S603 - argv from fixed client commands, no shell
                list(argv), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            return CommandResult(127, "", str(e))
        return CommandResult(p.returncode, p.stdout, p.stderr)


# Process names per client (lower case, without ``.exe``).
CLIENT_PROCESSES: dict[ClientId, frozenset[str]] = {
    "claude_code": frozenset({"claude"}),
    "claude_desktop": frozenset({"claude desktop", "claude"}),
    "cursor": frozenset({"cursor"}),
    "codex": frozenset({"codex"}),
    "opencode": frozenset({"opencode"}),
}


class ProcessProbe(Protocol):
    def running(self, client: ClientId) -> bool: ...


class PsutilProbe:
    def running(self, client: ClientId) -> bool:
        import psutil

        names = CLIENT_PROCESSES[client]
        for p in psutil.process_iter(["name"]):
            name = (p.info.get("name") or "").lower().removesuffix(".exe")
            if name in names:
                return True
        return False


def atomic_write(path: Path, data: str, *, encoding: str = "utf-8") -> None:
    """Replace ``path`` with ``data`` in one step; keep its permission bits. Never leaves a
    half-written config: on failure the original is untouched."""
    tmp = path.with_name(f".{path.name}.selfmcp-tmp")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with open(tmp, "w", encoding=encoding, newline="") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _icacls(runner: CommandRunner, path: Path, user: str) -> None:
    r = runner.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"])
    if not r.ok:
        raise PermissionError(f"could not make {path} owner-only: {r.stderr.strip()}")


def _user() -> str:
    import getpass

    return os.environ.get("USERNAME") or getpass.getuser()


def private_dir(path: Path, os_name: OsName, runner: CommandRunner,
                user: Callable[[], str] = _user) -> Path:
    """Create ``path`` (and parents) and make it owner-only."""
    path.mkdir(parents=True, exist_ok=True)
    if os_name == "windows":
        _icacls(runner, path, user())
    else:
        os.chmod(path, 0o700)
    return path


def write_private_file(path: Path, data: str, os_name: OsName, runner: CommandRunner,
                       user: Callable[[], str] = _user) -> None:
    """Write ``data`` to a new owner-only file (replacing an earlier copy atomically)."""
    tmp = path.with_name(f".{path.name}.selfmcp-tmp")
    if os_name == "windows":
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write("")
        _icacls(runner, tmp, user())
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(data)
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(data)
    os.replace(tmp, path)
