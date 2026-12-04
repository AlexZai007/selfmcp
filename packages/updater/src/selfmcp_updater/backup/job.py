"""The nightly backup and the weekly check (ARCH §14.2; ADR 0074 #4, ADR 0078).

``run_backup``: init the repository if it is new -> ``pg_dump`` into
``<data>/backup/db.dump`` -> list the sources of ``BACKUP_SOURCES`` that exist (a missing
*required* one fails the run before anything is sent) plus every ``backup: true``
connector volume mounted at ``connectors/volumes/<instance>/<name>`` and the list of those
volumes (``backup/volumes.json``) -> one restic snapshot tagged with the app version and
migration head -> ``forget`` with the 7/4/6 retention. ``run_check``: ``restic check
--read-data-subset=5%``. Each returns a ``BackupRun`` (scrubbed error text) for the
``backup_run`` table; nothing here raises for an expected failure.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.backups import (
    CHECK_SUBSET,
    NEVER_BACKED_UP,
    RETENTION,
    BackupRepo,
    BackupRun,
    BackupSource,
    PgDumper,
    Retention,
    snapshot_tags,
    sources_for,
)
from selfmcp_core.scrub import scrub
from selfmcp_updater.backup.plan import DUMP_FILE, VOLUMES_FILE, BackupPlan
from selfmcp_updater.backup.restic import ResticRepo, bytes_added


class SourceMissing(RuntimeError):
    pass


def collect_paths(data_dir: Path, plan: BackupPlan,
                  sources: Sequence[BackupSource] | None = None) -> tuple[list[str], list[str]]:
    """(relative paths to back up, source names included). Refuses a missing required
    source and any path of ``NEVER_BACKED_UP``."""
    paths: list[str] = []
    names: list[str] = []
    missing: list[str] = []
    for s in sources if sources is not None else sources_for(plan.files_opt_in):
        if s.name == "connector_volumes":
            continue  # only the volumes of the plan, below
        p = data_dir / s.path
        if (s.kind == "dir" and p.is_dir()) or (s.kind in ("file", "pg_dump") and p.is_file()):
            paths.append(s.path)
            names.append(s.name)
        elif s.required:
            missing.append(s.path)
    if missing:
        raise SourceMissing("required backup source missing: " + ", ".join(missing))
    for v in plan.volumes:
        if not (data_dir / v.rel).is_dir():
            raise SourceMissing(f"connector volume {v.volume} is not mounted at {v.rel}")
        paths.append(v.rel)
    if plan.volumes:
        names.append("connector_volumes")
        paths.append(VOLUMES_FILE)
    for rel in paths:
        if any(rel == n or rel.startswith(n.rstrip("/") + "/") for n in NEVER_BACKED_UP):
            raise SourceMissing(f"{rel} must never be backed up")
    return paths, names


def write_volume_list(data_dir: Path, plan: BackupPlan) -> None:
    out = data_dir / VOLUMES_FILE
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps([v.to_json() for v in plan.volumes], indent=1))
    os.replace(tmp, out)


async def run_backup(plan: BackupPlan, data_dir: Path, repo: BackupRepo, dumper: PgDumper, *,
                     clock: Clock = system_clock, retention: Retention = RETENTION,
                     log: Callable[[str], None] = lambda _m: None) -> BackupRun:
    started = clock.now()
    run_id = ids.new_id("bkp")
    sources: list[str] = []
    try:
        if await repo.init_if_missing():
            log("restic repository initialised")
        size = await dumper.dump(str(data_dir / DUMP_FILE))
        log(f"database dumped ({size} bytes)")
        write_volume_list(data_dir, plan)
        paths, sources = collect_paths(data_dir, plan)
        tags = snapshot_tags(plan.app_version, plan.migration_head)
        if isinstance(repo, ResticRepo):  # belt and braces: never the plain key, sockets
            snap = await repo.backup(paths, tags, excludes=[
                str(data_dir / n) for n in NEVER_BACKED_UP])
        else:
            snap = await repo.backup(paths, tags)
        log(f"snapshot {snap.id}")
        try:
            gone = await repo.forget(retention)
            if gone:
                log(f"forgot {len(gone)} old snapshot(s)")
        except Exception as e:  # a failed prune does not undo tonight's snapshot
            log(f"forget failed: {scrub(str(e))[:200]}")
        return BackupRun(run_id, "backup", started, "ok", clock.now(), snap.id,
                         bytes_added(snap), tuple(sources))
    except Exception as e:
        return BackupRun(run_id, "backup", started, "failed", clock.now(), None, None,
                         tuple(sources), scrub(f"{type(e).__name__}: {e}")[:500])


async def run_check(repo: BackupRepo, *, clock: Clock = system_clock,
                    subset: str = CHECK_SUBSET) -> BackupRun:
    started = clock.now()
    run_id = ids.new_id("bkp")
    try:
        ok = await repo.check(subset)
        return BackupRun(run_id, "check", started, "ok" if ok else "failed", clock.now(),
                         error=None if ok else "restic check found errors in the repository")
    except Exception as e:
        return BackupRun(run_id, "check", started, "failed", clock.now(),
                         error=scrub(f"{type(e).__name__}: {e}")[:500])


def run_to_json(r: BackupRun) -> dict[str, object]:
    def iso(t: datetime | None) -> str | None:
        return None if t is None else t.isoformat()

    return {"id": r.id, "kind": r.kind, "state": r.state, "started_at": iso(r.started_at),
            "finished_at": iso(r.finished_at), "snapshot_id": r.snapshot_id,
            "bytes_added": r.bytes_added, "sources": list(r.sources), "error": r.error}
