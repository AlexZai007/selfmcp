"""``BackupRepo`` over the restic binary (ARCH §14.2; ADR 0074 #4, ADR 0078).

Every call is an argument list without secrets: the repository string holds no
credentials, and the credentials plus ``RESTIC_PASSWORD`` reach restic only through the
environment of its own process (built from scratch, so nothing of the caller leaks in).
Paths are backed up relative to ``root`` (the data dir), so a snapshot restores into any
folder with the data dir's layout. Output is parsed from ``--json``.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.backups import (
    BACKUP_TAG,
    CHECK_SUBSET,
    Retention,
    Snapshot,
)
from selfmcp_core.scrub import scrub

OUT_CAP = 8 * 1024 * 1024
HOST = "selfmcp"  # fixed: a restore to a fresh host finds the snapshots by tag, not host


class ResticError(RuntimeError):
    def __init__(self, what: str, code: int, err: str) -> None:
        super().__init__(f"restic {what} exited {code}: {scrub(err.strip())[-400:]}")
        self.code = code


def _time(raw: str) -> datetime:
    # restic prints nanoseconds and a numeric offset; fromisoformat takes microseconds
    head, _, rest = raw.partition(".")
    frac, tz = rest, ""
    for sep in ("+", "-", "Z"):
        if sep in rest:
            i = rest.index(sep)
            frac, tz = rest[:i], rest[i:]
            break
    tz = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{head}.{(frac or '0')[:6].ljust(6, '0')}{tz}")


def snapshot_from_json(d: Mapping[str, Any]) -> Snapshot:
    tags = tuple(str(t) for t in d.get("tags") or ())
    kv = dict(t.split("=", 1) for t in tags if "=" in t)
    return Snapshot(id=str(d.get("short_id") or str(d["id"])[:8]), time=_time(str(d["time"])),
                    tags=tags, paths=tuple(str(p) for p in d.get("paths") or ()),
                    app_version=kv.get("version"), migration_head=kv.get("head"))


class ResticRepo:
    def __init__(self, repository: str, env: Mapping[str, str], *, root: str | Path,
                 binary: str = "restic", cacert: str | None = None,
                 cache_dir: str | None = None, timeout: float = 6 * 3600) -> None:
        self.repository, self.root, self.binary = repository, str(root), binary
        self._env = dict(env)
        self.cacert, self.cache_dir, self.timeout = cacert, cache_dir, timeout
        self.calls: list[list[str]] = []  # argument lists only (no secrets in them)

    def _proc_env(self) -> dict[str, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
               "HOME": os.environ.get("HOME", "/tmp"),  # noqa: S108 - restic's config dir
               "RESTIC_REPOSITORY": self.repository, **self._env}
        if self.cache_dir:
            env["RESTIC_CACHE_DIR"] = self.cache_dir
        return env

    async def _run(self, what: str, *args: str, ok: tuple[int, ...] = (0,),
                   cwd: str | None = None) -> tuple[int, bytes]:
        argv = [self.binary, *args]
        if self.cacert:
            argv[1:1] = ["--cacert", self.cacert]
        self.calls.append(argv)
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._proc_env(), cwd=cwd or self.root)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ResticError(what, -1, "timed out") from None
        code = proc.returncode if proc.returncode is not None else -1
        if code not in ok:
            raise ResticError(what, code, err.decode(errors="replace"))
        return code, out[:OUT_CAP]

    # ------------------------------------------------------------------ BackupRepo
    async def init_if_missing(self) -> bool:
        code, _ = await self._run("cat config", "cat", "config", ok=(0, 1, 10))
        if code == 0:
            return False
        await self._run("init", "init")
        return True

    async def backup(self, paths: Sequence[str], tags: Sequence[str],
                     excludes: Sequence[str] = ()) -> Snapshot:
        if not paths:
            raise ValueError("nothing to back up")
        args = ["backup", "--json", "--host", HOST]
        for t in tags:
            args += ["--tag", t]
        for e in excludes:
            args += ["--exclude", e]
        _, out = await self._run("backup", *args, "--", *paths)
        summary: dict[str, Any] = {}
        for line in out.decode(errors="replace").splitlines():
            if line.startswith("{") and '"summary"' in line:
                summary = json.loads(line)
        sid = summary.get("snapshot_id")
        if not sid:
            raise ResticError("backup", 0, "no snapshot id in the summary")
        snap = await self.snapshot(str(sid))
        object.__setattr__(snap, "_bytes_added", int(summary.get("data_added") or 0))
        return snap

    async def snapshot(self, sid: str) -> Snapshot:
        _, out = await self._run("snapshots", "snapshots", "--json", sid)
        rows = json.loads(out or b"[]")
        if not rows:
            raise ResticError("snapshots", 0, f"snapshot {sid[:12]} not found")
        return snapshot_from_json(rows[0])

    async def snapshots(self) -> Sequence[Snapshot]:
        _, out = await self._run("snapshots", "snapshots", "--json", "--tag", BACKUP_TAG)
        return sorted((snapshot_from_json(d) for d in json.loads(out or b"[]")),
                      key=lambda s: s.time)

    async def restore(self, snapshot_id: str, into: str) -> None:
        os.makedirs(into, exist_ok=True)
        await self._run("restore", "restore", snapshot_id, "--target", into)

    async def ls(self, snapshot_id: str) -> list[str]:
        """Every path in a snapshot (``restic ls --json``), relative to the data dir."""
        _, out = await self._run("ls", "ls", "--json", snapshot_id)
        paths: list[str] = []
        for line in out.decode(errors="replace").splitlines():
            if not line.startswith("{"):
                continue
            d = json.loads(line)
            if d.get("struct_type") == "node" or ("path" in d and "type" in d):
                paths.append(str(d["path"]).lstrip("/"))
        return paths

    async def forget(self, retention: Retention) -> Sequence[str]:
        _, out = await self._run("forget", "forget", "--json", *retention.forget_args())
        gone: list[str] = []
        for group in json.loads(out or b"[]") or []:
            for d in group.get("remove") or []:
                gone.append(str(d.get("short_id") or d.get("id"))[:8])
        return gone

    async def check(self, subset: str = CHECK_SUBSET) -> bool:
        code, _ = await self._run("check", "check", f"--read-data-subset={subset}", ok=(0, 1))
        return code == 0


def bytes_added(snap: Snapshot) -> int | None:
    v = getattr(snap, "_bytes_added", None)
    return int(v) if v is not None else None
