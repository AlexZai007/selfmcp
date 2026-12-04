"""Backup job and the data side of a restore (ADR 0078) over a file-system fake of restic:
what goes in, what never does, a missing required source, and a restore into a fresh data
dir that moves whatever is in the way aside instead of deleting it."""

from __future__ import annotations

import json
import os
import secrets
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.backups import (
    BACKUP_TAG,
    Retention,
    Snapshot,
    snapshot_tags,
)
from selfmcp_updater.backup import job
from selfmcp_updater.backup import restore as rs
from selfmcp_updater.backup.plan import BackupPlan, PlanError, VolumeRef

pytestmark = pytest.mark.m6


class DirRepo:
    """restic stand-in: a snapshot is a copy of the listed paths under ``root``."""

    def __init__(self, store: Path, root: Path, clock: FrozenClock) -> None:
        self.store, self.root, self.clock = store, root, clock
        self.snaps: list[Snapshot] = []
        self.initialised = False
        self.backed_up: list[list[str]] = []

    async def init_if_missing(self) -> bool:
        was = self.initialised
        self.initialised = True
        return not was

    async def backup(self, paths: Sequence[str], tags: Sequence[str]) -> Snapshot:
        sid = secrets.token_hex(4)
        self.backed_up.append(list(paths))
        for p in paths:
            src, dst = self.root / p, self.store / sid / p
            dst.parent.mkdir(parents=True, exist_ok=True)
            (shutil.copytree if src.is_dir() else shutil.copy2)(src, dst)
        kv = dict(t.split("=", 1) for t in tags if "=" in t)
        snap = Snapshot(sid, self.clock.now(), tuple(tags), tuple(paths), kv.get("version"),
                        kv.get("head"))
        self.snaps.append(snap)
        return snap

    async def snapshots(self) -> Sequence[Snapshot]:
        return list(self.snaps)

    async def restore(self, snapshot_id: str, into: str) -> None:
        shutil.copytree(self.store / snapshot_id, into, dirs_exist_ok=True)

    async def forget(self, retention: Retention) -> Sequence[str]:
        return []

    async def check(self, subset: str = "5%") -> bool:
        return True


class FileDumper:
    def __init__(self, db: dict[str, str]) -> None:
        self.db = db

    async def dump(self, out_path: str) -> int:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(json.dumps(self.db))  # noqa: ASYNC240
        return len(self.db)

    async def restore(self, dump_path: str) -> None:
        self.db.clear()
        self.db.update(json.loads(Path(dump_path).read_text()))  # noqa: ASYNC240


def plan(**kw: object) -> BackupPlan:
    data = {"v": 1, "target": {"kind": "s3", "settings": {
        "bucket": "b", "access_key_id": "AK" + secrets.token_hex(4),
        "endpoint": "https://s3.example.org"}},
        "secrets": {"secret_access_key": secrets.token_urlsafe(16)},
        "restic_password": secrets.token_urlsafe(24), "app_version": "0.1.0",
        "migration_head": "0010_m6_ops_history", **kw}
    return BackupPlan.from_json(data)


def seed(data: Path) -> None:
    (data / "notes" / ".git").mkdir(parents=True)
    (data / "notes" / "inbox.md").write_text("note one")
    (data / "notes" / ".git" / "HEAD").write_text("ref: refs/heads/main")
    (data / "outbox" / "sent" / "ab").mkdir(parents=True)
    (data / "outbox" / "sent" / "ab" / "ab12").write_bytes(b"")
    (data / "secrets").mkdir()
    (data / "secrets" / "server.key").write_bytes(os.urandom(32))
    (data / "secrets" / "server.key.wrapped").write_bytes(b"skw1" + os.urandom(40))
    (data / "setup").mkdir()
    (data / "setup" / "state.json").write_text("{}")
    (data / "connectors" / "sources").mkdir(parents=True)
    (data / "connectors" / "sources" / "fx.tar.gz").write_bytes(b"tgz")
    (data / "tmp").mkdir()
    (data / "tmp" / "scratch").write_text("x")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(datetime(2026, 12, 4, 2, 30, tzinfo=UTC))


async def test_backup_takes_the_sources_and_never_the_plain_key(tmp_path, clock):
    data = tmp_path / "data"
    seed(data)
    vol = VolumeRef("u_echo", "state", "selfmcp-conn-u_echo-state")
    (data / vol.rel).mkdir(parents=True)
    (data / vol.rel / "echo-state.json").write_text('{"counter": 3}')
    repo = DirRepo(tmp_path / "repo", data, clock)
    run = await job.run_backup(plan(volumes=[vol.to_json()]), data, repo,
                               FileDumper({"t": "1"}), clock=clock)
    assert run.state == "ok" and run.snapshot_id and run.error is None
    paths = repo.backed_up[0]
    assert {"backup/db.dump", "notes", "outbox/sent", "secrets/server.key.wrapped", "setup",
            "connectors/sources", vol.rel, "backup/volumes.json"} <= set(paths)
    assert not [p for p in paths if p in ("secrets/server.key", "tmp", "secrets")]
    assert {"pg_dump", "outbox_sent", "connector_volumes", "server_key_wrapped"} <= set(
        run.sources)
    assert repo.snaps[0].tags == snapshot_tags("0.1.0", "0010_m6_ops_history")
    assert BACKUP_TAG in repo.snaps[0].tags
    assert json.loads((data / "backup" / "volumes.json").read_text()) == [vol.to_json()]


async def test_a_missing_required_source_fails_before_anything_is_sent(tmp_path, clock):
    data = tmp_path / "data"
    seed(data)
    (data / "secrets" / "server.key.wrapped").unlink()  # vault never unlocked since setup
    repo = DirRepo(tmp_path / "repo", data, clock)
    run = await job.run_backup(plan(), data, repo, FileDumper({}), clock=clock)
    assert run.state == "failed" and "server.key.wrapped" in (run.error or "")
    assert repo.backed_up == []
    # a planned volume that is not mounted
    (data / "secrets" / "server.key.wrapped").write_bytes(b"x")
    run = await job.run_backup(plan(volumes=[VolumeRef("u", "v", "selfmcp-conn-u-v")
                                             .to_json()]), data, repo, FileDumper({}),
                               clock=clock)
    assert run.state == "failed" and "not mounted" in (run.error or "")


async def test_errors_are_scrubbed(tmp_path, clock):
    p = plan()

    class Boom(DirRepo):
        async def init_if_missing(self) -> bool:
            raise RuntimeError(f"auth failed for {p.restic_password}")

    run = await job.run_backup(p, tmp_path, Boom(tmp_path, tmp_path, clock), FileDumper({}),
                               clock=clock)
    assert run.state == "failed" and p.restic_password not in (run.error or "")
    chk = await job.run_check(Boom(tmp_path, tmp_path, clock), clock=clock)
    assert chk.kind == "check" and chk.state == "ok"


async def test_restore_into_a_fresh_data_dir(tmp_path, clock):
    old, new, mounts = tmp_path / "old", tmp_path / "new", tmp_path / "vols"
    seed(old)
    vol = VolumeRef("u_echo", "state", "selfmcp-conn-u_echo-state")
    (old / vol.rel).mkdir(parents=True)
    (old / vol.rel / "echo-state.json").write_text('{"counter": 3}')
    db = {"note": "one"}
    repo = DirRepo(tmp_path / "repo", old, clock)
    first = await job.run_backup(plan(volumes=[vol.to_json()]), old, repo, FileDumper(db),
                                 clock=clock)
    clock.advance(timedelta(days=1))
    db["note"] = "two"
    second = await job.run_backup(plan(volumes=[vol.to_json()]), old, repo, FileDumper(db),
                                  clock=clock)
    assert first.snapshot_id != second.snapshot_id

    # the fresh host: its own empty-ish data dir made by the new stack
    (new / "secrets").mkdir(parents=True)
    fresh_key = os.urandom(32)
    (new / "secrets" / "server.key").write_bytes(fresh_key)
    (new / "notes").mkdir()
    (new / "notes" / "welcome.md").write_text("fresh")
    (new / "outbox" / "sent").mkdir(parents=True)  # empty: no data in it
    (mounts / vol.instance / vol.name).mkdir(parents=True)
    (mounts / vol.instance / vol.name / "stale").write_text("from the new runner")

    snap = await rs.fetch(repo, new)
    assert snap.id == second.snapshot_id
    v = rs.verify(new, snap, ["0010_m6_ops_history", "0009_x"])
    assert v.volumes == [vol] and v.migration_head == "0010_m6_ops_history"
    with pytest.raises(rs.RestoreError, match="newer release"):
        rs.verify(new, snap, ["0009_x"])
    placed = rs.place_files(new)
    assert {"notes", "outbox_sent", "server_key_wrapped", "setup", "connector_sources"} <= set(
        placed)
    assert (new / "notes" / "inbox.md").read_text() == "note one"
    assert (new / "outbox" / "sent" / "ab" / "ab12").exists()
    # the fresh notes went aside, the fresh plain key stays (the restored one is wrapped)
    asides = list(new.glob(".pre-restore-*"))
    assert len(asides) == 1 and (asides[0] / "notes" / "welcome.md").read_text() == "fresh"
    assert (new / "secrets" / "server.key").read_bytes() == fresh_key
    assert not (new / "tmp").exists()

    done = rs.fill_volumes(new, mounts, v.volumes)
    assert done == [vol.volume]
    target = mounts / vol.instance / vol.name
    assert json.loads((target / "echo-state.json").read_text()) == {"counter": 3}
    kept = list(target.glob(".pre-restore-*"))
    assert kept and (kept[0] / "stale").read_text() == "from the new runner"

    restored: dict[str, str] = {}
    await rs.restore_database(new, FileDumper(restored))
    assert restored == {"note": "two"}


async def test_fetch_picks_and_refuses(tmp_path, clock):
    repo = DirRepo(tmp_path / "repo", tmp_path, clock)
    with pytest.raises(rs.RestoreError, match="no SelfMCP snapshot"):
        await rs.fetch(repo, tmp_path)
    repo.snaps.append(Snapshot("abcd1234", clock.now(), ("other",), ()))
    with pytest.raises(rs.RestoreError):
        rs.pick_snapshot(repo.snaps)
    s = Snapshot("ef567890", clock.now(), (BACKUP_TAG,), ())
    assert rs.pick_snapshot([s], "ef56") == s
    with pytest.raises(rs.RestoreError):
        rs.pick_snapshot([s], "0000")


def test_plan_parsing():
    p = plan(volumes=[{"instance": "u_1", "name": "state", "volume": "selfmcp-conn-u_1-state"}])
    assert p.env()["AWS_SECRET_ACCESS_KEY"] == p.secrets["secret_access_key"]
    assert p.env()["RESTIC_PASSWORD"] == p.restic_password
    assert p.restic_password not in repr(p)
    assert BackupPlan.from_json(p.to_json()) == p
    for bad in ({"v": 2}, {**p.to_json(), "target": {"kind": "none"}},
                {**p.to_json(), "restic_password": "short"},
                {**p.to_json(), "secrets": {}},
                {**p.to_json(), "volumes": [{"instance": "../x", "name": "a", "volume": "v"}]},
                {**p.to_json(), "target": {"kind": "s3", "settings": {
                    "bucket": "b", "access_key_id": "a", "endpoint": "http://plain"}}}):
        with pytest.raises(PlanError):
            BackupPlan.from_json(bad)
    with pytest.raises(PlanError):
        BackupPlan.loads(b"not json")
