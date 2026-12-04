"""``python -m selfmcp_updater.backup <command>`` — the backup runner (ADR 0078).

Runs where restic and ``pg_dump`` are (the updater image), with the data volume at
``--data`` (default ``/data``). The plan (target, credentials, restic password, volumes)
is read from **stdin** as JSON; every command prints one JSON object on stdout.

    backup             pg_dump + restic backup + forget          (plan on stdin)
    check              restic check --read-data-subset=5%        (plan on stdin)
    snapshots          list SelfMCP snapshots                    (plan on stdin)
    ls                 the paths in a snapshot (--snapshot)      (plan on stdin)
    restore-fetch      restic restore -> <data>/backup/staging/restore, then verify
    restore-files      move the restored sources into the data dir
    restore-volumes    copy restored connector volumes into the ones mounted at --mounts
    restore-db         pg_restore of the restored dump

Env: ``SELFMCP_BACKUP_PG_URL`` (owner URL, for dump and restore), optional
``SELFMCP_BACKUP_CACERT`` (a CA file for an S3 endpoint with a private CA),
``SELFMCP_BACKUP_CACHE`` (restic cache folder).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from selfmcp_updater.backup import job
from selfmcp_updater.backup import restore as rs
from selfmcp_updater.backup.pg import PgDumpCli
from selfmcp_updater.backup.plan import BackupPlan, PlanError
from selfmcp_updater.backup.restic import ResticRepo


def _plan() -> BackupPlan:
    raw = sys.stdin.buffer.read(1024 * 1024)
    return BackupPlan.loads(raw)


def _repo(plan: BackupPlan, data: Path) -> ResticRepo:
    return ResticRepo(plan.target.repository(), plan.env(), root=data,
                      cacert=os.environ.get("SELFMCP_BACKUP_CACERT") or None,
                      cache_dir=os.environ.get("SELFMCP_BACKUP_CACHE") or None)


def _pg() -> PgDumpCli:
    url = os.environ.get("SELFMCP_BACKUP_PG_URL")
    if not url:
        raise PlanError("SELFMCP_BACKUP_PG_URL is not set")
    return PgDumpCli(url)


def known_heads() -> list[str]:
    """Every migration revision this release knows (a backup from a newer head is
    refused: its schema cannot be loaded by this code)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from selfmcp_core.db.migrate import MIGRATIONS_DIR

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return [r.revision for r in ScriptDirectory.from_config(cfg).walk_revisions()]


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


async def _main(ns: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    data = Path(ns.data)
    cmd = ns.command
    if cmd == "backup":
        plan = _plan()
        run = await job.run_backup(plan, data, _repo(plan, data), _pg(), log=_log)
        return (0 if run.state == "ok" else 1), job.run_to_json(run)
    if cmd == "check":
        run = await job.run_check(_repo(_plan(), data))
        return (0 if run.state == "ok" else 1), job.run_to_json(run)
    if cmd == "snapshots":
        snaps = await _repo(_plan(), data).snapshots()
        return 0, {"snapshots": [{"id": s.id, "time": s.time.isoformat(), "tags": list(s.tags),
                                  "version": s.app_version, "head": s.migration_head}
                                 for s in snaps]}
    if cmd == "ls":
        repo = _repo(_plan(), data)
        snap = rs.pick_snapshot(await repo.snapshots(), ns.snapshot)
        return 0, {"snapshot": snap.id, "paths": await repo.ls(snap.id)}
    if cmd == "restore-fetch":
        snap = await rs.fetch(_repo(_plan(), data), data, ns.snapshot)
        v = rs.verify(data, snap, known_heads())
        return 0, {"snapshot": v.snapshot, "version": v.app_version,
                   "head": v.migration_head, "sources": v.sources,
                   "volumes": [x.to_json() for x in v.volumes]}
    if cmd == "restore-files":
        return 0, {"placed": rs.place_files(data, log=_log)}
    if cmd == "restore-volumes":
        return 0, {"volumes": rs.fill_volumes(data, Path(ns.mounts), rs.staged_volumes(data),
                                              log=_log)}
    if cmd == "restore-db":
        kept = await rs.restore_database(data, _pg())
        return 0, {"database": "restored", "previous_kept_as": kept}
    raise PlanError(f"unknown command {cmd}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m selfmcp_updater.backup",
                                description=__doc__.split("\n\n")[0] if __doc__ else None)
    p.add_argument("command", choices=["backup", "check", "snapshots", "ls", "restore-fetch",
                                       "restore-files", "restore-volumes", "restore-db"])
    p.add_argument("--data", default=os.environ.get("SELFMCP_DATA_DIR", "/data"))
    p.add_argument("--snapshot", default="latest")
    p.add_argument("--mounts", default="/vols")
    ns = p.parse_args(argv)
    try:
        code, out = asyncio.run(_main(ns))
    except (PlanError, rs.RestoreError, OSError, RuntimeError, ValueError) as e:
        from selfmcp_core.scrub import scrub

        code, out = 2, {"error": scrub(f"{type(e).__name__}: {e}")[:600]}
    print(json.dumps(out, sort_keys=True), flush=True)
    return code
