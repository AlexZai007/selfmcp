"""The updater's state file on its own volume (ARCH §14.1; ADR 0074 #3).

``FileUpdaterStore`` implements ``contracts.updater.UpdaterStore``: atomic replace (temp
file, fsync, rename, fsync of the folder), mode 0600. ``lock()`` is an exclusive
``flock`` on a sibling file, so the daemon and a CLI command never run an update at the
same time.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

from selfmcp_core.contracts.updater import UPDATER_STATE_FILE, UpdaterState


class Busy(RuntimeError):
    """Another updater process holds the lock."""


class FileUpdaterStore:
    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / UPDATER_STATE_FILE
        self.lock_path = self.path.with_name("state.lock")

    def load(self) -> UpdaterState | None:
        try:
            text = self.path.read_text("utf-8")
        except FileNotFoundError:
            return None
        return UpdaterState.loads(text)

    def save(self, state: UpdaterState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, state.dumps().encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        if os.name != "posix":  # the folder fsync is POSIX-only (tests run on Windows too)
            return
        dfd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    @contextlib.contextmanager
    def lock(self, *, wait: bool = False) -> Iterator[None]:
        import fcntl  # the updater runs on Linux; imported here so Windows can import us

        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                raise Busy("another updater run is in progress") from None
            yield
        finally:
            os.close(fd)  # closing drops the lock
