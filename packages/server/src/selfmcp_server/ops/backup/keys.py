"""The server keys in a backup (ADR 0074 #4, ADR 0078).

``secrets/server.key.wrapped`` holds vaultd's ``server.key`` and the app's key files
(``secrets/*.key``: the app server key behind the owner's authenticator secret and the
setup choices, the outbox, files and call-log keys), sealed together by vaultd under the
vault key VK. VK opens with the vault password or the recovery phrase, so a restore to a
fresh host gets every key back with either, and the backup never holds a key in plain.

Wrapping needs the vault unlocked: the app re-wraps whenever it sees the vault unlocked
and the key set changed (``KeyWrapKeeper``), and ``selfmcp backup wrap-keys`` does it on
demand. Installing keys never deletes: a different existing file is renamed
``<name>.replaced-<time>``, and a wrap of a different key set keeps the previous wrapped
file the same way.

``server.key.wrapped.fp`` (a hash of the key names and of hashes of their values, never a
key) records which key set the wrapped file holds: a backup whose current set differs is
not reported ok (a key made while the vault was locked would be lost by a restore).
``secrets/restore.in-progress`` (written by ``restore-keys``) keeps the keeper from
re-wrapping a fresh host's keys over the restored file while a restore runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

WRAPPED = "server.key.wrapped"
WRAPPED_FP = "server.key.wrapped.fp"
RESTORE_MARKER = "restore.in-progress"
MARKER_MAX_AGE_S = 3600  # a marker left by a crashed restore stops counting after this
KEY_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,59}\.key$")
MAX_KEY_BYTES = 4096


def collect_app_keys(secrets_dir: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    if not secrets_dir.is_dir():
        return out
    for p in sorted(secrets_dir.iterdir()):
        if KEY_NAME.match(p.name) and p.is_file() and not p.is_symlink() \
                and 0 < p.stat().st_size <= MAX_KEY_BYTES:
            out[p.name] = p.read_bytes()
    return out


def fingerprint(keys: Mapping[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(keys):
        h.update(name.encode() + b"\0" + hashlib.sha256(keys[name]).digest())
    return h.hexdigest()


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _write_private(path: Path, data: bytes, *, keep_old: bool = False) -> None:
    """Atomic write through a unique temporary name (concurrent writers never share one).
    With ``keep_old`` a different existing file is kept as ``<name>.replaced-<time>``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".new", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if keep_old and path.is_file() and path.read_bytes() != data:
            os.link(path, path.with_name(f"{path.name}.replaced-{_stamp()}-"
                                         f"{os.urandom(3).hex()}"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)  # our own temporary file, never data
        raise


def wrapped_fingerprint(secrets_dir: Path) -> str | None:
    p = secrets_dir / WRAPPED_FP
    if not (secrets_dir / WRAPPED).is_file() or not p.is_file():
        return None
    return p.read_text().strip() or None


def key_set_state(secrets_dir: Path) -> dict[str, Any]:
    """Does the wrapped file hold the current key set? ``fresh`` False means a backup now
    would not carry every key (the vault must be unlocked once to re-wrap)."""
    keys = collect_app_keys(secrets_dir)
    stored = wrapped_fingerprint(secrets_dir)
    return {"fresh": stored is not None and stored == fingerprint(keys),
            "wrapped": (secrets_dir / WRAPPED).is_file(), "app_keys": len(keys)}


def restore_in_progress(secrets_dir: Path) -> bool:
    p = secrets_dir / RESTORE_MARKER
    try:
        return time.time() - p.stat().st_mtime < MARKER_MAX_AGE_S
    except FileNotFoundError:
        return False


async def wrap_keys(vault: Any, secrets_dir: Path) -> dict[str, Any]:
    """Seal the current key set under VK into ``secrets/server.key.wrapped``. Raises the
    vault's ``VaultLocked`` when the vault is locked."""
    keys = collect_app_keys(secrets_dir)
    wrapped = await vault.wrap_server_key(keys)
    fp = fingerprint(keys)
    # a re-wrap of the same key set (new nonce, nightly) replaces in place; a different
    # set, or a file of unknown content (e.g. just restored), is kept aside first
    same_set = wrapped_fingerprint(secrets_dir) == fp
    _write_private(secrets_dir / WRAPPED, wrapped, keep_old=not same_set)
    _write_private(secrets_dir / WRAPPED_FP, (fp + "\n").encode())
    return {"wrapped": WRAPPED, "app_keys": sorted(keys), "fingerprint": fp}


async def install_keys(vault: Any, secrets_dir: Path, wrapped: bytes | None = None
                       ) -> dict[str, Any]:
    """Open the wrapped key set with the unlocked vault: vaultd installs its own key, the
    app keys are written here. ``wrapped`` is the restored file as read **before** the
    vault was unlocked (default: read it now). Returns what changed (names only)."""
    path = secrets_dir / WRAPPED
    if wrapped is None:
        if not path.is_file():
            raise FileNotFoundError(f"{WRAPPED} is not in the restored data")
        wrapped = path.read_bytes()
    keys = await vault.unwrap_server_key(wrapped)
    stamp = _stamp()
    written, kept = [], []
    for name, value in sorted(keys.items()):
        if not KEY_NAME.match(name):
            raise ValueError(f"refusing key file name {name[:40]!r}")
        target = secrets_dir / name
        if target.is_file() and target.read_bytes() == value:
            kept.append(name)
            continue
        if target.exists():
            os.rename(target, secrets_dir / f"{name}.replaced-{stamp}")
        _write_private(target, value)
        written.append(name)
    # the restored wrapped file is the source of truth again (a keeper tick may have
    # replaced it; the old one is kept as .replaced-<time>)
    _write_private(path, wrapped, keep_old=True)
    _write_private(secrets_dir / WRAPPED_FP, (fingerprint(keys) + "\n").encode())
    return {"written": written, "unchanged": kept}



class KeyWrapKeeper:
    """Re-wraps the key set when the vault is unlocked and the set changed since the last
    wrap (a new key file appears the first time a module needs it). One status call per
    ``every_s``; never raises."""

    def __init__(self, vault: Any, secrets_dir: Path, *, every_s: float = 300) -> None:
        self.vault, self.secrets_dir, self.every_s = vault, secrets_dir, every_s
        self.last: str | None = None
        self._task: asyncio.Task[None] | None = None

    async def tick(self) -> bool:
        try:
            keys = collect_app_keys(self.secrets_dir)
            fp = fingerprint(keys)
            if fp == self.last and (self.secrets_dir / WRAPPED).is_file():
                return False
            if restore_in_progress(self.secrets_dir):
                return False  # never wrap a fresh host's keys over a restored file
            st = await self.vault.status()
            if st.state != "unlocked":
                return False
            await wrap_keys(self.vault, self.secrets_dir)
            self.last = fp
            log.info("server keys wrapped for backups", extra={"fields": {
                "app_keys": len(keys)}})
            return True
        except Exception as exc:  # best effort; the backup job reports a missing wrap
            log.warning("could not wrap the server keys: %s", type(exc).__name__)
            return False

    async def _loop(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(self.every_s)

    async def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._loop(),
                                                            name="backup-key-wrap")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
