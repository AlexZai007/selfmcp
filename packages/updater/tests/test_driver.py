"""The updater driver over the M6 fakes (ADR 0074, 0075): apply, every rollback path,
refusals, waits, crash recovery, key rotation, no self-update."""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.releases import InstalledRelease, Release
from selfmcp_core.testing.m6_fakes import (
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
from selfmcp_updater.driver import SELF_COMPONENT, Updater
from selfmcp_updater.testing import FakeAppOps

pytestmark = pytest.mark.m6

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
KEY = fake_key("release")


@dataclass
class RecordingStack(FakeStack):
    ups: list[dict[str, str]] = field(default_factory=list)
    fail_new: bool = False  # compose fails for the new release only (not the rollback)

    async def up(self, images: Mapping[str, str], *, recreate_vaultd: bool,
                 unpin: Any = ()) -> None:
        self.ups.append(dict(images))
        if self.fail_new and images.get("app") != images_for("0.1.0")["app"]:
            raise RuntimeError("compose: no space left on device")
        await super().up(images, recreate_vaultd=recreate_vaultd, unpin=unpin)


@dataclass
class Bed:
    up: Updater
    feed: FakeReleaseFeed
    stack: RecordingStack
    snaps: FakeDbSnapshots
    mig: FakeMigrator
    gate: FakeHealthGate
    ops: FakeAppOps
    store: FakeUpdaterStore
    clock: list[datetime]

    def publish(self, rel: Release, **kw: Any) -> None:
        self.feed.publish(rel, kw.pop("key", KEY), **kw)

    @property
    def state(self) -> Any:
        return self.store.load()


def make_bed(*, channel: str = "stable") -> Bed:
    snaps = FakeDbSnapshots(db={"head": "0009_x", "notes": 1})
    mig = FakeMigrator(db=snaps.db)
    old = images_for("0.1.0")
    stack = RecordingStack(running={k: v for k, v in old.items() if k != SELF_COMPONENT})
    gate = FakeHealthGate()
    ops = FakeAppOps(gate=gate, running={"u_burst"})
    store = FakeUpdaterStore()
    clock = [NOW]
    feed = FakeReleaseFeed()
    up = Updater(store=store, feed=feed, verifier=FakeVerifier(), stack=stack,
                 snapshots=snaps, migrator=mig, ops=ops, clock=lambda: clock[0],
                 rng=random.Random(7), record_retry_s=0.0)
    up.initialise(InstalledRelease(version="0.1.0", seq=1, migration_head="0009_x",
                                   images=old, channel=channel),  # type: ignore[arg-type]
                  KEY.to_text())
    return Bed(up, feed, stack, snaps, mig, gate, ops, store, clock)


def ready(seq: int = 2, **kw: Any) -> Release:
    """Published four days ago: past the 72 h lag."""
    return release(seq=seq, published_at=NOW - timedelta(days=4), **kw)


async def test_good_update_applies_in_order() -> None:
    b = make_bed()
    b.publish(ready())
    out = await b.up.check(manual=True)
    assert out.outcome == "done", out
    s = b.state
    assert s.installed.seq == 2 and s.run is None and s.history[0].phase == "done"
    assert [p for p, _ in s.history[0].steps] == [
        "maintenance", "snapshot", "pull", "migrate", "up", "health", "finishing", "done"]
    assert b.stack.calls[:2] == ["maintenance:on", "stop"]
    assert b.stack.calls[-1] == "maintenance:off"
    assert b.ops.calls.index("stop_runners") < b.ops.calls.index("resume")
    assert b.ops.running == {"u_burst"}  # service connectors back
    assert b.snaps.snapshots and not b.snaps.restored
    assert b.mig.db["head"] == "0010_m6_ops_history"
    assert b.ops.records[0].outcome == "done"
    assert "cleanup" in b.ops.calls


async def test_updater_never_redeploys_itself() -> None:
    b = make_bed()
    b.publish(ready())
    await b.up.check(manual=True)
    assert all(SELF_COMPONENT not in imgs for imgs in b.stack.ups)
    # the release's own updater digest is recorded as pinned, for a manual self-update
    assert b.state.installed.images[SELF_COMPONENT] == ready().images[SELF_COMPONENT]


async def test_bad_update_rolls_back_without_db_restore() -> None:
    b = make_bed()
    b.publish(ready())
    b.gate.failing = {"oauth_refresh"}
    b.snaps.db["notes"] = 2  # a write made just before the update

    async def heal_on_rollback() -> list[str]:  # the old version is healthy again
        b.gate.failing = set()
        return await FakeAppOps.resume_services(b.ops)

    calls = {"n": 0}
    orig = b.ops.resume_services

    async def resume() -> list[str]:
        calls["n"] += 1
        return await (heal_on_rollback() if calls["n"] == 2 else orig())

    b.ops.resume_services = resume  # type: ignore[method-assign]
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    run = b.state.history[0]
    assert run.failed_phase == "health" and "oauth_refresh" in (run.error or "")
    assert not b.snaps.restored  # expand-only: no restore
    assert b.snaps.db["notes"] == 2  # nothing lost
    assert b.stack.ups[-1] == {k: v for k, v in images_for("0.1.0").items()
                               if k != SELF_COMPONENT}
    assert b.stack.maintenance.on is False
    assert b.state.installed.seq == 1 and 2 in b.state.bad_seqs
    assert b.ops.running == {"u_burst"}
    again = await b.up.check(manual=True)
    assert again.outcome == "rejected" and "marked_bad" in again.message


async def test_failed_migration_keeps_writes_made_during_maintenance() -> None:
    """Postgres rolled the failed upgrade back: the DB is at the old head, so nothing is
    restored and a refresh-token rotation made after the snapshot survives."""
    b = make_bed()
    b.publish(ready())
    b.mig.fail = True
    orig = b.mig.upgrade

    async def rotate_then_fail(image: str, head: str) -> None:
        b.snaps.db["refresh_token"] = "rotated-during-maintenance"  # after the snapshot
        await orig(image, head)

    b.mig.upgrade = rotate_then_fail  # type: ignore[method-assign]
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    run = b.state.history[0]
    assert run.failed_phase == "migrate"
    assert [p for p, _ in run.steps][-3:] == ["migrate", "rollback", "rolled_back"]
    assert b.snaps.restored == []
    assert b.snaps.db["refresh_token"] == "rotated-during-maintenance"
    assert b.snaps.db["head"] == "0009_x"
    assert 2 not in b.state.bad_seqs and b.state.attempts == {2: 1}


async def test_half_applied_migration_restores_the_database() -> None:
    b = make_bed()
    b.publish(ready())
    b.mig.fail, b.mig.partial = True, True
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    run = b.state.history[0]
    assert [p for p, _ in run.steps][-3:] == ["restore_db", "rollback", "rolled_back"]
    assert b.snaps.restored == [run.snapshot_id]
    assert "half_migrated" not in b.snaps.db and b.snaps.db["head"] == "0009_x"


async def test_unreadable_head_after_a_failed_migration_restores() -> None:
    b = make_bed()
    b.publish(ready())
    b.mig.fail, b.mig.unreadable = True, True
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    assert b.snaps.restored == [b.state.history[0].snapshot_id]


async def test_image_landing_on_another_head_is_refused_without_restore() -> None:
    b = make_bed()
    b.publish(ready())
    b.mig.lands_at = "0011_other"
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    assert "0011_other" in (b.state.history[0].error or "")
    assert b.snaps.restored == [] and 2 in b.state.bad_seqs
    assert b.state.installed.migration_head == "0009_x"


async def test_counted_failures_mark_bad_at_the_limit_and_unmark_clears() -> None:
    b = make_bed()
    b.publish(ready())
    b.stack.fail_new = True  # compose failing with no failed container: not proven
    for n in (1, 2):
        assert (await b.up.check(manual=True)).outcome == "rolled_back"
        assert b.state.attempts == {2: n} and not b.state.bad_seqs
    assert (await b.up.check(manual=True)).outcome == "rolled_back"
    assert 2 in b.state.bad_seqs
    assert "marked_bad" in (await b.up.check(manual=True)).message
    b.up.unmark(2)
    assert not b.state.bad_seqs and not b.state.attempts
    b.stack.fail_new = False
    assert (await b.up.check(manual=True)).outcome == "done"
    assert b.state.attempts == {}


async def test_rollback_unpins_components_the_release_added() -> None:
    b = make_bed()
    b.publish(ready(images={**images_for("0.2.0"),
                            "runner-node": "r.example/node@sha256:" + "e" * 64}))
    b.gate.failing = {"healthz"}

    async def heal() -> list[str]:
        b.gate.failing = set()
        return []

    calls = {"n": 0}
    orig = b.ops.resume_services

    async def resume() -> list[str]:
        calls["n"] += 1
        return await (heal() if calls["n"] == 2 else orig())

    b.ops.resume_services = resume  # type: ignore[method-assign]
    assert (await b.up.check(manual=True)).outcome == "rolled_back"
    assert b.stack.unpinned == ["runner-node"]


async def test_hold_set_while_a_check_awaits_the_feed_is_kept() -> None:
    b = make_bed()
    b.publish(ready())
    orig = b.feed.fetch

    async def slow(channel: str) -> tuple[bytes, str]:
        b.up.hold(True)  # the panel's hold lands while the check is running
        return await orig(channel)

    b.feed.fetch = slow  # type: ignore[method-assign]
    out = await b.up.check()
    assert out.outcome == "waiting"
    assert b.state.held is True


async def test_same_seq_once_expired_is_refused_and_freeze_is_visible() -> None:
    b = make_bed()
    b.up.initialise(b.state.installed, KEY.to_text(), expires_at=NOW + timedelta(days=5))
    b.publish(ready(seq=1, valid_for=timedelta(days=14)))
    assert (await b.up.check()).outcome == "up_to_date"
    exp = b.state.installed_expires_at
    assert exp == NOW - timedelta(days=4) + timedelta(days=14)  # re-signed: moved forward
    assert b.state.last_verified_at == NOW and not b.state.frozen(NOW)
    b.clock[0] = exp + timedelta(hours=1)
    out = await b.up.check()
    assert out.outcome == "rejected" and out.message.startswith("expired")
    assert b.state.frozen(b.clock[0]) and b.state.last_verified_at == NOW
    b.feed.published.clear()  # the feed goes dark
    out = await b.up.check()
    assert out.outcome == "unreachable" and "frozen" in out.message


@pytest.mark.parametrize("what", ["pull", "dump", "up"])
async def test_environmental_failures_do_not_mark_the_release_bad(what: str) -> None:
    b = make_bed()
    b.publish(ready())
    if what == "pull":
        b.stack.fail_pull = True
    elif what == "up":
        b.stack.fail_new = True  # compose failed, no container of the release did
    else:
        b.snaps.fail_dump = True
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    assert b.state.bad_seqs == frozenset()
    assert b.state.attempts == ({2: 1} if what == "up" else {})
    assert not b.snaps.restored
    assert b.stack.maintenance.on is False


async def test_expand_only_violation_stops_before_migrating() -> None:
    b = make_bed()
    b.publish(ready())
    b.mig.violations = ["0011_x.py:12: drop_column"]
    out = await b.up.check(manual=True)
    assert out.outcome == "rolled_back"
    assert b.mig.db["head"] == "0009_x"  # migration never ran
    assert 2 in b.state.bad_seqs
    assert "expand-only" in (b.state.history[0].error or "")


async def test_failed_rollback_keeps_maintenance_and_waits_for_the_owner() -> None:
    b = make_bed()
    b.publish(ready())
    b.gate.failing = {"healthz"}
    out = await b.up.check(manual=True)
    assert out.outcome == "failed"
    assert b.stack.maintenance.on is True
    assert b.state.run is not None and b.state.run.phase == "failed"
    blocked = await b.up.check(manual=True)
    assert blocked.outcome == "needs_owner"
    b.gate.failing = set()
    resumed = await b.up.resume()
    assert resumed.outcome == "rolled_back"
    assert b.stack.maintenance.on is False and b.state.run is None


async def test_prepare_failure_changes_nothing() -> None:
    b = make_bed()
    b.publish(ready())
    b.ops.fail_prepare = True
    out = await b.up.check(manual=True)
    assert out.outcome == "failed"
    assert b.stack.calls == [] and b.state.run is None and b.state.installed.seq == 1


@pytest.mark.parametrize(("rel", "reason"), [
    (lambda: ready(seq=1, version="0.0.9"), "up_to_date"),
    (lambda: release(seq=1, published_at=NOW - timedelta(days=40), valid_for=timedelta(days=30)),
     "expired"),
    (lambda: release(seq=3, published_at=NOW - timedelta(days=31), valid_for=timedelta(days=30)),
     "expired"),
    (lambda: ready(seq=3, min_from=2), "too_old"),
    (lambda: ready(seq=3, channel="alpha"), "wrong_channel"),
])
async def test_refusals_touch_nothing(rel: Any, reason: str) -> None:
    b = make_bed()
    r = rel()
    b.publish(r)
    if r.channel == "alpha":  # a stable feed serving an alpha release (mirror mix-up)
        b.feed.published["stable"] = b.feed.published["alpha"]
    out = await b.up.check(manual=True)
    if reason == "up_to_date":
        assert out.outcome == "up_to_date"
    else:
        assert out.outcome == "rejected" and out.message.startswith(reason), out
        assert b.state.last_reject is not None and b.state.last_reject[0] == reason
    assert b.stack.calls == [] and b.state.installed.seq == 1


async def test_downgrade_after_an_update_is_refused() -> None:
    b = make_bed()
    b.publish(ready(seq=3))
    assert (await b.up.check(manual=True)).outcome == "done"
    b.publish(ready(seq=2))
    out = await b.up.check(manual=True)
    assert out.outcome == "rejected" and out.message.startswith("downgrade")
    assert b.state.installed.seq == 3


async def test_bad_signature_and_wrong_key_refused() -> None:
    b = make_bed()
    b.publish(ready(), tamper=True)
    out = await b.up.check(manual=True)
    assert out.message.startswith("bad_signature") or out.message.startswith("malformed")
    b.publish(ready(), key=fake_key("attacker"))
    out = await b.up.check(manual=True)
    assert out.outcome == "rejected" and out.message.startswith("bad_signature")
    assert b.stack.calls == []


async def test_unreachable_feed_is_not_a_rejection() -> None:
    b = make_bed()
    out = await b.up.check()
    assert out.outcome == "unreachable" and b.state.last_reject is None
    assert b.state.last_check_at == NOW


async def test_stable_lag_holds_even_for_update_now() -> None:
    b = make_bed()
    b.publish(release(seq=2, published_at=NOW - timedelta(hours=1)))
    out = await b.up.check(manual=True)
    assert out.outcome == "waiting" and "(lag)" in out.message
    assert b.stack.calls == []


async def test_window_is_picked_once_and_then_applied() -> None:
    b = make_bed()
    b.publish(ready())
    out = await b.up.check()
    assert out.outcome == "waiting" and "(window)" in out.message
    first = b.state.pending.apply_at
    assert 3 <= first.hour < 5
    b.clock[0] = first - timedelta(minutes=1)
    assert (await b.up.check()).outcome == "waiting"
    assert b.state.pending.apply_at == first  # stored, not re-drawn
    assert not b.up.due()
    b.clock[0] = first + timedelta(seconds=1)
    assert b.up.due()
    assert (await b.up.check()).outcome == "done"


async def test_hold_waits_and_update_now_overrides_it() -> None:
    b = make_bed()
    b.publish(ready())
    b.up.hold(True)
    out = await b.up.check()
    assert out.outcome == "waiting" and "(held)" in out.message
    assert (await b.up.check(manual=True)).outcome == "done"


async def test_alpha_channel_has_no_lag() -> None:
    b = make_bed(channel="alpha")
    b.publish(release(seq=2, channel="alpha", published_at=NOW - timedelta(hours=1)))
    assert (await b.up.check(manual=True)).outcome == "done"


async def test_vaultd_recreated_only_when_its_digest_changes() -> None:
    b = make_bed()
    same = dict(images_for("0.2.0"))
    same["vaultd"] = images_for("0.1.0")["vaultd"]
    b.publish(ready(images=same))
    await b.up.check(manual=True)
    assert b.stack.vaultd_recreated == 0
    b.publish(ready(seq=3))
    await b.up.check(manual=True)
    assert b.stack.vaultd_recreated == 1


async def test_key_rotation_applies_after_the_release() -> None:
    b = make_bed()
    new = fake_key("next")
    b.publish(ready(next_key=new.to_text()))
    assert (await b.up.check(manual=True)).outcome == "done"
    assert b.state.trusted_key == new.to_text()
    b.publish(ready(seq=3), key=KEY)  # the old key is no longer trusted
    out = await b.up.check(manual=True)
    assert out.outcome == "rejected" and out.message.startswith("bad_signature")
    b.publish(ready(seq=3), key=new)
    assert (await b.up.check(manual=True)).outcome == "done"


async def test_crash_mid_health_is_rolled_back_on_restart() -> None:
    b = make_bed()
    b.publish(ready())
    b.gate.failing = {"tools_list"}
    # simulate a crash: run the apply until the health phase, then drop the process
    orig = b.up._move

    def crash(run: Any, to: Any, **kw: Any) -> Any:
        moved = orig(run, to, **kw)
        if to == "health":
            raise SystemExit("killed")
        return moved

    b.up._move = crash  # type: ignore[method-assign]
    with pytest.raises(SystemExit):
        await b.up.check(manual=True)
    assert b.state.run.phase == "health"
    b.gate.failing = set()
    fresh = Updater(store=b.store, feed=b.feed, verifier=FakeVerifier(), stack=b.stack,
                    snapshots=b.snaps, migrator=b.mig, ops=b.ops, clock=lambda: b.clock[0])
    assert fresh.due()
    out = await fresh.check()
    assert out.outcome == "rolled_back"
    assert fresh.state.run is None and fresh.state.installed.seq == 1
    assert b.stack.maintenance.on is False


def _crash_at(b: Bed, at: str) -> None:
    """Drop the process right after the state save that enters phase ``at``."""
    orig = b.up._move

    def crash(run: Any, to: Any, **kw: Any) -> Any:
        moved = orig(run, to, **kw)
        if to == at:
            raise SystemExit("killed")
        return moved

    b.up._move = crash  # type: ignore[method-assign]


def _restart(b: Bed) -> Updater:
    return Updater(store=b.store, feed=b.feed, verifier=FakeVerifier(), stack=b.stack,
                   snapshots=b.snaps, migrator=b.mig, ops=b.ops, clock=lambda: b.clock[0],
                   record_retry_s=0.0)


@pytest.mark.parametrize("at", ["finishing", "done"])
async def test_crash_after_a_healthy_update_keeps_the_install_record(at: str) -> None:
    b = make_bed()
    new = fake_key("next")
    rel = ready(next_key=new.to_text())
    b.publish(rel)
    _crash_at(b, at)
    with pytest.raises(SystemExit):
        await b.up.check(manual=True)
    # the save that entered the phase already holds the new install record
    s = b.state
    assert s.installed.seq == 2 and s.trusted_key == new.to_text()
    assert s.installed_expires_at == rel.expires_at and 2 not in s.attempts
    fresh = _restart(b)
    out = await fresh.check()
    assert fresh.state.run is None and fresh.state.installed.seq == 2
    assert fresh.state.history[0].phase == "done"
    assert b.stack.maintenance.on is False
    assert out.outcome == "done"
    assert [r.id for r in b.ops.records] == [fresh.state.history[0].id]  # copied once
    assert b.stack.running["app"] == rel.images["app"]  # never rolled back
    # the rotated key is trusted: the next release signed by it applies
    b.publish(ready(seq=3), key=new)
    assert (await fresh.check(manual=True)).outcome == "done"


async def test_finishing_run_from_an_old_state_file_adopts_the_install_record() -> None:
    b = make_bed()
    rel = ready()
    b.publish(rel)
    _crash_at(b, "finishing")
    with pytest.raises(SystemExit):
        await b.up.check(manual=True)
    # what an updater before ADR 0084 left: the run in finishing, the old release
    old = b.state
    b.store.save(replace(old, installed=replace(old.installed, seq=1, version="0.1.0"),
                         attempts={2: 1}))
    fresh = _restart(b)
    await fresh.recover()
    s = fresh.state
    assert s.run is None and s.installed.seq == 2
    assert s.installed.images == rel.images and 2 not in s.attempts
    await fresh.recover()  # idempotent
    assert fresh.state.installed.seq == 2


async def test_history_copy_is_retried_then_delivered_at_the_next_check() -> None:
    b = make_bed()
    b.publish(ready())
    b.ops.fail_record = 2  # the app is still settling after maintenance
    assert (await b.up.check(manual=True)).outcome == "done"
    assert len(b.ops.records) == 1 and b.state.unrecorded == ()
    b.publish(ready(seq=3))
    b.ops.fail_record = 10  # every try of this run fails
    assert (await b.up.check(manual=True)).outcome == "done"
    run_id = b.state.history[0].id
    assert b.state.unrecorded == (run_id,) and len(b.ops.records) == 1
    b.ops.fail_record = 0
    fresh = _restart(b)  # the pending copy survives a restart (state file)
    assert (await fresh.check()).outcome == "up_to_date"
    assert fresh.state.unrecorded == () and b.ops.records[-1].id == run_id
    assert b.store.load() is not None and '"unrecorded": []' in (b.store.text or "")


async def test_state_survives_round_trips() -> None:
    b = make_bed()
    b.publish(ready())
    await b.up.check()
    text = b.store.text
    assert text is not None and '"pending"' in text
    assert b.store.load() == b.up.state


# ------------------------------------------------------------------ several stacks (ADR 0106)
posix_only = pytest.mark.skipif(__import__("sys").platform == "win32",
                                reason="the updater runs on Linux (flock)")


@posix_only
async def test_one_stack_per_host_updates_at_a_time(tmp_path: Any) -> None:
    from selfmcp_updater.host import HostDir

    a, b = make_bed(), make_bed()
    a.up.host = b.up.host = HostDir(tmp_path)
    for bed in (a, b):
        bed.publish(ready())
    with a.up.host.apply_lock():  # stack A is in maintenance
        out = await b.up.check(manual=True)
    assert out.outcome == "waiting" and "another stack" in out.message, out
    assert b.state.installed.seq == 1 and b.state.pending.seq == 2
    assert b.up.due()  # it tries again at its next tick
    out = await b.up.check()
    assert out.outcome == "done", out


@posix_only
async def test_a_release_that_failed_on_one_stack_is_skipped_by_the_others(
        tmp_path: Any) -> None:
    from selfmcp_updater.host import HostDir

    host = HostDir(tmp_path)
    canary, other = make_bed(), make_bed()
    canary.up.host = other.up.host = host
    for bed in (canary, other):
        bed.publish(ready())
    orig_run = canary.gate.run

    async def fail_once(*a: Any, **kw: Any) -> Any:  # the new version fails, the old is fine
        canary.gate.failing = {"healthz"} if canary.gate.runs == 0 else set()
        return await orig_run(*a, **kw)

    canary.gate.run = fail_once  # type: ignore[method-assign]
    out = await canary.up.check(manual=True)
    assert out.outcome == "rolled_back", out
    assert host.is_bad(2)
    out = await other.up.check(manual=True)
    assert out.outcome == "rejected" and "marked_bad" in out.message, out
    assert other.state.installed.seq == 1 and other.stack.ups == []
    other.up.unmark(2)  # the owner cleared it on any stack: the host forgets it
    assert host.is_bad(2) is None
    assert (await other.up.check(manual=True)).outcome == "done"
