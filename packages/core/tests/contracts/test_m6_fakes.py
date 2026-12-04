"""M6 fakes (ADR 0074) driven the way the updater and backup jobs will drive them: a
reference walk of the state machine over the ports, so WS-Updater has an executable spec."""

from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.contracts import backups, releases, updater
from selfmcp_core.contracts.updater import Maintenance, advance, rollback_plan
from selfmcp_core.testing.m6_fakes import (
    FakeBackupRepo,
    FakeCollector,
    FakeDbSnapshots,
    FakeHealthGate,
    FakeMigrator,
    FakeReleaseFeed,
    FakeStack,
    FakeUpdaterStore,
    FakeVerifier,
    fake_key,
    images_for,
    release,
)

pytestmark = pytest.mark.m6
T0 = datetime(2026, 1, 1, tzinfo=UTC)


async def apply_once(stack, snaps, migrator, health, rel, inst, now):
    """Minimal reference driver: the order and the rollback rule from the contract."""
    r = updater.UpdateRun(id="upd_t", from_version=inst.version, from_seq=inst.seq,
                          from_images=inst.images, from_head=inst.migration_head,
                          to_version=rel.version, to_seq=rel.seq, to_images=rel.images,
                          to_head=rel.migration_head, started_at=now)
    await stack.set_maintenance(Maintenance(on=True, reason="update", since=now))
    await stack.stop_for_update()
    try:
        r = advance(r, "snapshot", now, snapshot_id=await snaps.dump(f"pre-{rel.seq}"))
        r = advance(r, "pull", now)
        await stack.pull(rel.images)
        assert not await migrator.expand_only_violations(rel.images["app"],
                                                         inst.migration_head)
        r = advance(r, "migrate", now)
        try:
            await migrator.upgrade(rel.images["app"], rel.migration_head)
        except RuntimeError as e:
            if await migrator.current_head() not in (inst.migration_head,
                                                     rel.migration_head):
                r = advance(r, "restore_db", now, error=str(e))
                await snaps.restore(r.snapshot_id)
            raise
        r = advance(r, "up", now)
        await stack.up(rel.images, recreate_vaultd=False)
        r = advance(r, "health", now)
        if not (await health.run()).ok:
            raise RuntimeError("health gate failed")
        r = advance(advance(r, "finishing", now), "done", now)
    except Exception as e:  # every failure takes the rollback path
        if r.phase not in ("rollback", "restore_db"):
            r = advance(r, "rollback", now, error=str(e))
        elif r.phase == "restore_db":
            r = advance(r, "rollback", now)
        plan = rollback_plan(r)
        await stack.up(plan.redeploy_images, recreate_vaultd=plan.recreate_vaultd)
        r = advance(r, "rolled_back", now)
    await stack.set_maintenance(Maintenance(on=False))
    return r


def world(**fail):
    inst = releases.InstalledRelease("0.1.0", 1, "0009_m5_tool_call_write_key",
                                     images_for("0.1.0"))
    stack = FakeStack(running=dict(inst.images), fail_up=fail.get("up", False))
    snaps = FakeDbSnapshots(db={"head": inst.migration_head, "notes": 3})
    mig = FakeMigrator(snaps.db, fail=fail.get("migrate", False),
                       partial=fail.get("partial", False))
    health = FakeHealthGate(failing=set(fail.get("health", ())))
    return inst, stack, snaps, mig, health


async def test_good_update_applies():
    inst, stack, snaps, mig, health = world()
    rel = release(seq=2)
    r = await apply_once(stack, snaps, mig, health, rel, inst, T0)
    assert r.phase == "done" and stack.running == rel.images
    assert snaps.db["head"] == rel.migration_head and not stack.maintenance.on
    assert stack.calls[:2] == ["maintenance:on", "stop"]


async def test_half_applied_migration_restores_db_and_old_images():
    inst, stack, snaps, mig, health = world(migrate=True, partial=True)
    r = await apply_once(stack, snaps, mig, health, release(seq=2), inst, T0)
    assert r.phase == "rolled_back" and r.failed_phase == "migrate"
    assert snaps.restored == [r.snapshot_id] and "half_migrated" not in snaps.db
    assert stack.running == inst.images and rollback_plan(r).restore_db


async def test_failed_migration_rolled_back_by_postgres_restores_nothing():
    inst, stack, snaps, mig, health = world(migrate=True)
    r = await apply_once(stack, snaps, mig, health, release(seq=2), inst, T0)
    assert r.phase == "rolled_back" and r.failed_phase == "migrate"
    assert snaps.restored == [] and snaps.db["head"] == inst.migration_head


async def test_failed_health_rolls_back_without_db_restore():
    inst, stack, snaps, mig, health = world(health={"oauth_refresh"})
    rel = release(seq=2)
    r = await apply_once(stack, snaps, mig, health, rel, inst, T0)
    assert r.phase == "rolled_back" and r.failed_phase == "health"
    assert snaps.restored == []  # expand-only: old code runs on the migrated DB
    assert snaps.db["head"] == rel.migration_head and stack.running == inst.images
    assert not stack.maintenance.on


async def test_feed_and_verifier():
    k = fake_key()
    feed = FakeReleaseFeed()
    feed.publish(release(seq=2), k)
    raw, sig = await feed.fetch("stable")
    assert releases.check_signed(raw, sig, releases.KeyRing(k), FakeVerifier()).seq == 2
    feed.publish(release(seq=3), k, tamper=True)
    raw, sig = await feed.fetch("stable")
    with pytest.raises(releases.BadSignature):
        releases.check_signed(raw, sig, releases.KeyRing(k), FakeVerifier())
    feed.fail = True
    with pytest.raises(ConnectionError):
        await feed.fetch("stable")


def test_store_round_trips():
    st = updater.UpdaterState(installed=releases.InstalledRelease(
        "0.1.0", 1, "0009_m5_tool_call_write_key", images_for("0.1.0")),
        trusted_key=fake_key().to_text())
    store = FakeUpdaterStore()
    assert store.load() is None
    store.save(st)
    assert store.load() == st


async def test_backup_repo_and_retention():
    repo = FakeBackupRepo(files={"notes/a.md": b"a", "outbox/sent/d1": b"", "tmp/x": b"x"})
    with pytest.raises(RuntimeError):
        await repo.backup(["notes"], ["selfmcp"])
    assert await repo.init_if_missing() and not await repo.init_if_missing()
    for day in range(40):
        repo.now = T0 + timedelta(days=day)
        snap = await repo.backup(["notes", "outbox/sent"], backups.snapshot_tags("0.1.0", "h"))
    await repo.restore(snap.id, "/restore")
    assert set(repo.restored_into["/restore"]) == {"notes/a.md", "outbox/sent/d1"}
    await repo.forget(backups.RETENTION)
    assert 7 <= len(await repo.snapshots()) <= 7 + 4 + 6
    assert await repo.check()
    repo.corrupt = True
    assert not await repo.check()


def test_collector_sees_only_the_payload():
    from selfmcp_core.contracts import stats
    body = stats.StatsPayload(
        version="0.1.0", os_bucket="linux", ram_bucket="2-4G", mode="local",
        client_family_buckets={"codex": "1-10"}, modules=("notes",), error_kinds={},
        health_counters={}, catalog_ids_allow_listed=(), daily_id="a" * 32).to_bytes()
    c = FakeCollector()
    c.accept(body, {"content-type": "application/json"})
    assert c.received[0][1] == {"content-type": "application/json"}
