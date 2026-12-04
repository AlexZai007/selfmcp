"""The data-side steps of ``RESTORE_ORDER`` (ADR 0074 #4, ADR 0078): ``fetch`` (restic
restore of a snapshot into a staging folder on the data volume), ``verify`` (tags,
required files, migration head known to this release), ``files`` (sources moved into
place), connector volumes, ``database`` (``pg_restore``).

Nothing that exists is deleted: a non-empty target is moved under
``<data>/.pre-restore-<time>/`` (or ``.pre-restore-<time>/`` inside a volume) before the
restored copy takes its place. The staging folder lives under ``backup/staging`` (never
backed up) on the same file system, so every move is a rename.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_core.contracts.backups import (
    BACKUP_SOURCES,
    BACKUP_TAG,
    BackupRepo,
    PgDumper,
    Snapshot,
)
from selfmcp_updater.backup.plan import DUMP_FILE, VOLUMES_FILE, VolumeRef

STAGING = "backup/staging/restore"
REQUIRED_IN_SNAPSHOT = (DUMP_FILE, "secrets/server.key.wrapped")


class RestoreError(RuntimeError):
    pass


def pick_snapshot(snaps: Sequence[Snapshot], wanted: str = "latest") -> Snapshot:
    ours = [s for s in snaps if BACKUP_TAG in s.tags]
    if not ours:
        raise RestoreError("the repository holds no SelfMCP snapshot")
    if wanted == "latest":
        return max(ours, key=lambda s: s.time)
    for s in ours:
        if s.id == wanted or s.id.startswith(wanted):
            return s
    raise RestoreError(f"no snapshot {wanted[:16]!r} in the repository")


async def fetch(repo: BackupRepo, data_dir: Path, wanted: str = "latest") -> Snapshot:
    snap = pick_snapshot(await repo.snapshots(), wanted)
    staging = data_dir / STAGING
    if staging.exists() and any(staging.iterdir()):
        aside(data_dir, STAGING, _stamp())
    staging.mkdir(parents=True, exist_ok=True)
    await repo.restore(snap.id, str(staging))
    return snap


@dataclass
class Verified:
    snapshot: str
    app_version: str | None
    migration_head: str | None
    volumes: list[VolumeRef] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)


def verify(data_dir: Path, snap: Snapshot, known_heads: Iterable[str] | None = None
           ) -> Verified:
    staging = data_dir / STAGING
    missing = [p for p in REQUIRED_IN_SNAPSHOT if not (staging / p).is_file()]
    if missing:
        raise RestoreError("the snapshot lacks " + ", ".join(missing))
    if known_heads is not None and snap.migration_head not in set(known_heads):
        raise RestoreError(
            f"the backup was made by a newer release (migration {snap.migration_head}); "
            "install that release first")
    vols = staged_volumes(data_dir)
    present = [s.name for s in BACKUP_SOURCES if (staging / s.path).exists()]
    return Verified(snap.id, snap.app_version, snap.migration_head, vols, present)


def staged_volumes(data_dir: Path) -> list[VolumeRef]:
    vf = data_dir / STAGING / VOLUMES_FILE
    if not vf.is_file():
        return []
    return [VolumeRef.from_json(v) for v in json.loads(vf.read_text())]


def _stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def aside(root: Path, rel: str, stamp: str) -> Path | None:
    """Move ``root/rel`` to ``root/.pre-restore-<stamp>/rel`` (never delete)."""
    src = root / rel
    if not src.exists() and not src.is_symlink():
        return None
    dst = root / f".pre-restore-{stamp}" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dst)
    return dst


def _empty(p: Path) -> bool:
    return p.is_dir() and not p.is_symlink() and not any(p.iterdir())


def place_files(data_dir: Path, *, log: Callable[[str], None] = lambda _m: None
                ) -> list[str]:
    """Move every restored source (but the dump and the connector volumes) into the data
    dir. Returns the sources placed."""
    staging = data_dir / STAGING
    stamp = _stamp()
    placed: list[str] = []
    for s in BACKUP_SOURCES:
        if s.kind == "pg_dump" or s.name == "connector_volumes":
            continue
        src = staging / s.path
        if not src.exists():
            continue
        dst = data_dir / s.path
        if dst.exists() and not _empty(dst):
            moved = aside(data_dir, s.path, stamp)
            log(f"{s.path}: the existing copy moved to {moved.relative_to(data_dir)}"
                if moved else f"{s.path}: nothing to move aside")
        elif _empty(dst):
            dst.rmdir()  # an empty folder holds no data
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        placed.append(s.name)
    return placed


def _copy_owned(src: Path, dst: Path) -> None:
    """Copy a tree keeping modes and owners (restic restored them; we run as root)."""
    for root, dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        target = dst / rel
        target.mkdir(exist_ok=True)
        st = os.lstat(root)
        os.chmod(target, st.st_mode & 0o7777)
        _chown(target, st)
        for name in list(dirs):
            p = Path(root) / name
            if p.is_symlink():  # os.walk does not descend into it; copy the link itself
                os.symlink(os.readlink(p), target / name)
                _chown(target / name, os.lstat(p), follow=False)
                dirs.remove(name)
        for name in files:
            p = Path(root) / name
            if p.is_symlink():
                os.symlink(os.readlink(p), target / name)
                _chown(target / name, os.lstat(p), follow=False)
                continue
            shutil.copy2(p, target / name)
            _chown(target / name, os.lstat(p))


def _chown(p: Path, st: os.stat_result, *, follow: bool = True) -> None:
    if os.geteuid() != 0:
        return
    os.chown(p, st.st_uid, st.st_gid, follow_symlinks=follow)


def fill_volumes(data_dir: Path, mounts: Path, vols: Sequence[VolumeRef], *,
                 log: Callable[[str], None] = lambda _m: None) -> list[str]:
    """Copy each restored ``connectors/volumes/<instance>/<name>`` into the Docker volume
    mounted at ``mounts/<instance>/<name>``. Whatever a volume already holds is moved to
    ``.pre-restore-<time>/`` inside it first."""
    staging = data_dir / STAGING
    stamp = _stamp()
    done: list[str] = []
    for v in vols:
        src = staging / v.rel
        dst = mounts / v.instance / v.name
        if not src.is_dir():
            raise RestoreError(f"the snapshot lacks the volume {v.volume}")
        if not dst.is_dir():
            raise RestoreError(f"volume {v.volume} is not mounted at {dst}")
        existing = [p for p in dst.iterdir() if not p.name.startswith(".pre-restore-")]
        if existing:
            keep = dst / f".pre-restore-{stamp}"
            keep.mkdir()
            for p in existing:
                os.rename(p, keep / p.name)
            log(f"{v.volume}: existing content kept in {keep.name}")
        _copy_owned(src, dst)
        done.append(v.volume)
    return done


async def restore_database(data_dir: Path, dumper: PgDumper) -> str | None:
    """Returns the name the previous database is kept under (``PgDumpCli``)."""
    dump = data_dir / STAGING / DUMP_FILE
    if not dump.is_file():
        raise RestoreError("the snapshot lacks the database dump")
    kept = await dumper.restore(str(dump))
    return kept if isinstance(kept, str) else None
