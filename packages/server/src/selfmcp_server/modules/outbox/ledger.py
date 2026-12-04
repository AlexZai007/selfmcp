"""Send ledger: one marker per draft that started sending, kept outside Postgres.

The ``pending -> sending`` compare-and-set stops a double click. It does not survive a
database restore (ARCH §7.2, O25): a draft sent after the snapshot is ``pending`` again once
the snapshot is back. The ledger is what remembers. A marker is created (exclusive create,
atomic on every OS) before the tool runs; a second claim of the same idempotency key fails
and the draft is closed as ``failed`` / ``already_attempted`` instead of going out twice.

Backups (ADR 0041 #3, ADR 0078): the markers live on the app data volume and are in every
restic snapshot (taken after the database dump, so a send claimed during the backup is
still blocked). A send made after the snapshot has no marker in it; a restore therefore
closes every draft the snapshot left ``pending`` or ``sending`` (``selfmcp backup
close-drafts``) instead of letting it be approved again.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import time
from pathlib import Path
from typing import Protocol

KEEP_S = 90 * 24 * 3600  # drafts live 24 h; snapshots older than this are not restored


class SendLedger(Protocol):
    def claim(self, idempotency_key: str) -> bool: ...  # False = already claimed
    def release(self, idempotency_key: str) -> None: ...  # refused before any upstream call
    def prune(self, now_ts: float | None = None) -> int: ...


class MemoryLedger:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    def claim(self, idempotency_key: str) -> bool:
        if idempotency_key in self.keys:
            return False
        self.keys.add(idempotency_key)
        return True

    def release(self, idempotency_key: str) -> None:
        self.keys.discard(idempotency_key)

    def prune(self, now_ts: float | None = None) -> int:
        return 0


class FileLedger:
    def __init__(self, root: Path, *, keep_s: int = KEEP_S) -> None:
        self.root = root
        self.keep_s = keep_s

    def _path(self, idempotency_key: str) -> Path:
        name = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return self.root / name[:2] / name

    def claim(self, idempotency_key: str) -> bool:
        path = self._path(idempotency_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        return True

    def release(self, idempotency_key: str) -> None:
        """Only for a send refused before any upstream call (vault locked, tool changed)."""
        with contextlib.suppress(FileNotFoundError):
            self._path(idempotency_key).unlink()

    def prune(self, now_ts: float | None = None) -> int:
        """Drop markers older than ``keep_s``. Markers are empty files; nothing else lives
        under ``root``."""
        if not self.root.is_dir():
            return 0
        cutoff = (time.time() if now_ts is None else now_ts) - self.keep_s
        removed = 0
        for path in self.root.glob("*/*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
