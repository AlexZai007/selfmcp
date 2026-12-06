"""Several stacks on one host (ADR 0106): one updater per stack, one shared folder.

Every stack's updater mounts the same named volume (``selfmcp-host-updates``):

- ``apply.lock``: an exclusive ``flock`` held for a whole apply, so only one stack on the
  host is in maintenance at a time (a rolling update; disk, CPU and the registry are not
  hit by every tenant at once). A stack that finds it taken waits for its next tick.
- ``bad/<seq>``: written when a release fails its health gate (or is otherwise proven
  faulty) on any stack; the other stacks refuse that release as ``marked_bad`` instead of
  trying it themselves. The first stack whose window comes is the canary.
  ``selfmcp-updater unmark <seq>`` on any stack removes the marker.

A single server has the same folder with one updater in it; nothing changes for it.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

from selfmcp_updater.store import Busy


class HostDir:
    def __init__(self, path: Path | str) -> None:
        self.root = Path(path)
        self.lock_path = self.root / "apply.lock"
        self.bad_dir = self.root / "bad"

    @contextlib.contextmanager
    def apply_lock(self) -> Iterator[None]:
        import fcntl  # Linux only, as the updater

        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("another stack on this host is updating") from None
            yield
        finally:
            os.close(fd)

    def is_bad(self, seq: int) -> str | None:
        """The reason another stack recorded, or None."""
        try:
            return (self.bad_dir / str(int(seq))).read_text("utf-8")[:300] or "failed"
        except FileNotFoundError:
            return None

    def mark_bad(self, seq: int, reason: str) -> None:
        self.bad_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.bad_dir / f".{int(seq)}.{os.getpid()}.tmp"
        tmp.write_text(reason[:300], "utf-8")
        os.replace(tmp, self.bad_dir / str(int(seq)))

    def unmark(self, seq: int) -> None:
        with contextlib.suppress(FileNotFoundError):
            (self.bad_dir / str(int(seq))).unlink()  # a marker, never user data
