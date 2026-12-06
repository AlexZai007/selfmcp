"""The updater driver (ARCH §14.1; ADR 0074, ADR 0076): daily check of the signed
``release.json``, the apply sequence and the rollback, over the ports of
``contracts.updater`` plus ``ports.AppOps``.

Rules it enforces:
- metadata is verified before it is parsed; bad signature, malformed, downgrade, expired,
  too old, marked bad and wrong channel are refused and recorded (``last_reject``);
- stable waits 72 h after publication and then for a random moment in 03:00-05:00 (picked
  once per release); a hold waits for the owner; "update now" skips the window and the
  hold, never the lag;
- maintenance on → worker and every connector runner stopped → ``pg_dump`` → pull →
  expand-only check in the new image → migrate → up (+ service connectors started again)
  → health gate → maintenance off;
- a failure redeploys the previous digests **without** a database restore; only a
  migration that left the database at neither the old nor the new head (a half-applied,
  non-transactional one) is restored from the snapshot (ADR 0081 #2). The release is
  marked bad on evidence (its containers failed health or exited, its migration is not
  expand-only or lands on another head) or after ``MAX_ATTEMPTS`` counted rollbacks;
  ``unmark`` clears it. A failed rollback leaves maintenance on for the owner;
- the updater never redeploys its own container (``SELF_COMPONENT``): a new updater
  digest is pinned and applied by the owner (``selfmcp-updater self-update``);
- once the health gate passes, the new install record (release, ``expires_at``, rotated
  key, cleared attempts) is written in the same state save that enters ``finishing``, so a
  crash after a healthy update never leaves the old release recorded (ADR 0084);
- the ``update_run`` copy is retried, and a run not delivered is kept in ``unrecorded``
  and sent again at the next check.

Locking is the caller's (``FileUpdaterStore.lock``): one run at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from selfmcp_core.contracts.releases import (
    CHECK_EVERY,
    STABLE_LAG,
    Apply,
    BadSignature,
    InstalledRelease,
    KeyRing,
    Reject,
    Release,
    ReleaseError,
    SignatureVerifier,
    check_signed,
    decide,
    parse_public_key,
    pick_apply_at,
)
from selfmcp_core.contracts.updater import (
    COUNTED_PHASES,
    MAX_ATTEMPTS,
    TERMINAL,
    DbSnapshots,
    Maintenance,
    Migrator,
    Pending,
    Phase,
    ReleaseFeed,
    StackControl,
    UpdateHistoryRow,
    UpdaterState,
    UpdaterStore,
    UpdateRun,
    advance,
    rollback_plan,
    utcnow,
)
from selfmcp_core.scrub import scrub
from selfmcp_updater.host import HostDir
from selfmcp_updater.ports import AppOps, HealthProbe
from selfmcp_updater.store import Busy

log = logging.getLogger(__name__)

SELF_COMPONENT = "updater"
ERROR_CHARS = 500
RECORD_TRIES = 3  # ``record-update`` execs per finished run before it waits for a check

Outcome = Literal["up_to_date", "unreachable", "rejected", "waiting", "done",
                  "rolled_back", "failed", "needs_owner", "not_initialised"]


class StepFailed(RuntimeError):
    """A step of the apply sequence failed; ``str`` is plain text for the panel.
    ``release_fault``: the release's own code is the proven cause (ADR 0081 #3)."""

    def __init__(self, message: str, *, release_fault: bool = False) -> None:
        super().__init__(message)
        self.release_fault = release_fault


class NotInitialised(RuntimeError):
    pass


@dataclass(frozen=True)
class CheckOutcome:
    outcome: Outcome
    message: str
    seq: int | None = None
    run: UpdateRun | None = None

    def to_json(self) -> dict[str, object]:
        return {"outcome": self.outcome, "message": self.message, "seq": self.seq,
                "run": self.run.to_json() if self.run else None}


def _err(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return scrub(text)[:ERROR_CHARS]


def deployable(images: Mapping[str, str]) -> dict[str, str]:
    """What ``StackControl.up`` may redeploy: every component but the updater itself."""
    return {k: v for k, v in images.items() if k != SELF_COMPONENT}


class Updater:
    def __init__(self, *, store: UpdaterStore, feed: ReleaseFeed, verifier: SignatureVerifier,
                 stack: StackControl, snapshots: DbSnapshots, migrator: Migrator,
                 ops: AppOps, clock: Callable[[], datetime] = utcnow,
                 rng: random.Random | None = None,
                 utc_offset: timedelta = timedelta(0),
                 record_retry_s: float = 2.0, host: HostDir | None = None) -> None:
        self.store, self.feed, self.verifier = store, feed, verifier
        self.stack, self.snapshots, self.migrator, self.ops = stack, snapshots, migrator, ops
        self.clock = clock
        self.rng = rng or random.Random(secrets.randbits(64))  # noqa: S311 - a time, not a key
        self.utc_offset = utc_offset
        self.record_retry_s = record_retry_s
        self.host = host  # other stacks on this host (ADR 0106), or None
        self._state: UpdaterState | None = None
        self.last_release: Release | None = None  # the last verified one (its changelog)

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> UpdaterState:
        if self._state is None:
            loaded = self.store.load()
            if loaded is None:
                raise NotInitialised("the updater has no installed release yet "
                                     "(selfmcp-updater init)")
            self._state = loaded
        return self._state

    def _save(self, state: UpdaterState) -> UpdaterState:
        self.store.save(state)
        self._state = state
        return state

    def _update(self, **changes: object) -> UpdaterState:
        """Save ``changes`` over the *current* state, so a hold the panel set while a
        check awaited the feed is never overwritten by an older copy."""
        return self._save(replace(self.state, **changes))  # type: ignore[arg-type]

    def _move(self, run: UpdateRun, to: Phase, *, error: str | None = None,
              **state: object) -> UpdateRun:
        """Advance ``run`` and save it together with ``state`` changes (one write)."""
        run = advance(run, to, self.clock(), error=error)
        self._update(run=run, **state)
        return run

    def initialise(self, installed: InstalledRelease, trusted_key: str, *,
                   expires_at: datetime | None = None) -> UpdaterState:
        parse_public_key(trusted_key)  # refuses a bad key before anything is written
        return self._save(UpdaterState(installed=installed, trusted_key=trusted_key,
                                       channel=installed.channel,
                                       installed_expires_at=expires_at,
                                       last_verified_at=self.clock() if expires_at else None))

    def hold(self, held: bool) -> UpdaterState:
        return self._update(held=held)

    def unmark(self, seq: int) -> UpdaterState:
        """Owner command: a release marked bad (or counted) may be tried again."""
        s = self.state
        if self.host is not None:
            self.host.unmark(seq)
        return self._update(bad_seqs=s.bad_seqs - {seq},
                            attempts={k: v for k, v in s.attempts.items() if k != seq})

    def due(self) -> bool:
        """Is a daily check or a planned apply due? (the daemon asks every few minutes)"""
        s, now = self.state, self.clock()
        if s.run is not None:
            return s.run.phase not in TERMINAL
        if s.last_check_at is None or now - s.last_check_at >= CHECK_EVERY:
            return True
        return bool(s.pending and s.pending.apply_at and now >= s.pending.apply_at
                    and s.pending.reason != "held")

    # ------------------------------------------------------------------ check
    async def check(self, *, manual: bool = False) -> CheckOutcome:
        """Fetch, verify, decide; apply when the verdict is ``Apply``. ``manual`` is the
        owner's "update now": no window and no hold, the stable lag still holds."""
        await self.deliver_records()
        state = self.state
        if state.run is not None:
            if state.run.phase == "failed":
                return CheckOutcome("needs_owner", "the last update failed and its rollback "
                                    "did not finish; run `selfmcp-updater resume`",
                                    state.run.to_seq, state.run)
            return await self.recover()
        now = self.clock()
        try:
            raw, sig = await self.feed.fetch(state.channel)
        except Exception as exc:  # environmental: retried at the next daily check
            self._update(last_check_at=now)
            frozen = " (updates are frozen: release metadata expired)" \
                if self.state.frozen(now) else ""
            return CheckOutcome("unreachable", _err(exc) + frozen)
        try:
            rel = check_signed(raw, sig, KeyRing(parse_public_key(state.trusted_key)),
                               self.verifier)
        except BadSignature as exc:
            return self._reject(Reject("bad_signature", _err(exc)), now)
        except ReleaseError as exc:
            return self._reject(Reject("malformed", _err(exc)), now)
        self.last_release = rel
        if now < rel.expires_at:
            self._update(last_verified_at=now)
        if rel.seq == state.installed.seq:
            if now >= rel.expires_at:
                return self._reject(Reject("expired", "release metadata has expired; "
                                           "updates are frozen until fresh metadata is "
                                           "published"), now)
            # re-signed metadata of the installed release moves its expiry forward
            self._update(last_check_at=now, pending=None, last_reject=None,
                         installed_expires_at=rel.expires_at)
            return CheckOutcome("up_to_date", f"release {rel.version} is installed", rel.seq)
        pending = state.pending if state.pending and state.pending.seq == rel.seq else None
        apply_at = pending.apply_at if pending else None
        if apply_at is None:
            lag = STABLE_LAG if rel.channel == "stable" and state.channel == "stable" \
                else timedelta(0)
            apply_at = pick_apply_at(max(now, rel.published_at + lag), self.utc_offset,
                                     self.rng)
        # a release another stack on this host proved faulty is refused here too
        host_bad = frozenset({rel.seq}) if self.host and self.host.is_bad(rel.seq) \
            else frozenset()
        verdict = decide(rel, state.installed, now, held=state.held and not manual,
                         bad_seqs=state.bad_seqs | host_bad,
                         apply_at=now if manual else apply_at)
        if isinstance(verdict, Reject):
            return self._reject(verdict, now, seq=rel.seq)
        if not isinstance(verdict, Apply):
            self._update(last_check_at=now, last_reject=None, pending=Pending(
                seq=rel.seq, version=rel.version, apply_at=apply_at, reason=verdict.reason))
            when = verdict.until.isoformat() if verdict.until else "the hold is released"
            return CheckOutcome("waiting", f"release {rel.version} waits ({verdict.reason}) "
                                f"until {when}", rel.seq)
        self._update(last_check_at=now, last_reject=None, pending=None)
        if self.host is None:
            return await self.apply(rel)
        with contextlib.ExitStack() as held_lock:
            try:
                held_lock.enter_context(self.host.apply_lock())
            except Busy:  # one stack in maintenance at a time: due again at the next tick
                self._update(pending=Pending(seq=rel.seq, version=rel.version, apply_at=now,
                                             reason="window"))
                return CheckOutcome("waiting", f"release {rel.version} waits: another "
                                    "stack on this host is updating", rel.seq)
            return await self.apply(rel)

    def _reject(self, r: Reject, now: datetime, *, seq: int | None = None) -> CheckOutcome:
        log.warning("release refused", extra={"fields": {"reason": r.reason}})
        self._update(last_check_at=now, last_reject=(r.reason, r.message), pending=None)
        return CheckOutcome("rejected", f"{r.reason}: {r.message}", seq)

    # ------------------------------------------------------------------ apply
    async def apply(self, rel: Release) -> CheckOutcome:
        state = self.state
        try:
            probe = await self.ops.prepare_health()
        except Exception as exc:  # the running app is not well: change nothing
            return CheckOutcome("failed", "could not prepare the health check on the "
                                f"running version: {_err(exc)}", rel.seq)
        now = self.clock()
        i = state.installed
        run = UpdateRun(id="upd_" + secrets.token_hex(8), from_version=i.version,
                        from_seq=i.seq, from_images=dict(i.images), from_head=i.migration_head,
                        to_version=rel.version, to_seq=rel.seq, to_images=dict(rel.images),
                        to_head=rel.migration_head, started_at=now, phase="maintenance",
                        steps=(("maintenance", now),))
        self._update(run=run, pending=None)
        migrated = False
        try:
            await self.stack.set_maintenance(Maintenance(on=True, reason="update", since=now))
            await self.stack.stop_for_update()
            await self.ops.stop_runners()
            run = self._move(run, "snapshot")
            sid = await self.snapshots.dump(f"pre-update-{rel.seq}")
            run = replace(run, snapshot_id=sid)
            run = self._move(run, "pull")
            await self.stack.pull(rel.images)
            found = await self.migrator.expand_only_violations(rel.image("app"),
                                                               i.migration_head)
            if found:
                raise StepFailed(f"the new migrations are not expand-only: {found[0]}",
                                 release_fault=True)
            run = self._move(run, "migrate")
            await self.migrator.upgrade(rel.image("app"), rel.migration_head)
            migrated = True
            head = await self.migrator.current_head()
            if head != rel.migration_head:
                # the image's own migrations (all checked expand-only) went elsewhere:
                # the old code still runs on it, but the recorded head would be wrong
                raise StepFailed(f"the database is at {head or 'an unreadable revision'} "
                                 f"after migrating, the release says {rel.migration_head}",
                                 release_fault=True)
            run = self._move(run, "up")
            await self.stack.up(deployable(rel.images),
                                recreate_vaultd=rel.images.get("vaultd") != i.images.get("vaultd"))
            await self.ops.resume_services()
            run = self._move(run, "health")
            report = await self.ops.health_gate(probe).run()
            if not report.ok:
                detail = "; ".join(f"{r.name}: {r.detail}" for r in report.results
                                   if not r.ok)[:300]
                raise StepFailed("health check failed: " + (", ".join(report.failed())
                                                            or "too slow")
                                 + (f" ({detail})" if detail else ""), release_fault=True)
        except Exception as exc:
            log.warning("update failed", extra={"fields": {"phase": run.phase}})
            fault = isinstance(exc, StepFailed) and exc.release_fault
            return await self._finish(await self._rollback(
                run, _err(exc), probe, release_fault=fault, migrated=migrated), probe)
        # The new version is healthy: record it as installed in the same save that enters
        # ``finishing``. A crash from here on only leaves maintenance to switch off
        # (``recover``); the release, its expiry and a rotated key are never lost.
        ring = KeyRing(parse_public_key(state.trusted_key)).rotate(rel)
        run = self._move(
            run, "finishing", trusted_key=ring.current.to_text(), last_reject=None,
            installed_expires_at=rel.expires_at,
            attempts={k: v for k, v in self.state.attempts.items() if k != rel.seq},
            installed=InstalledRelease(version=rel.version, seq=rel.seq,
                                       migration_head=rel.migration_head,
                                       images=dict(rel.images), channel=state.channel))
        try:
            await self.stack.set_maintenance(Maintenance(on=False))
        except Exception as exc:  # the new version is healthy; the flag is retried below
            run = replace(run, error=f"maintenance off: {_err(exc)}")
        run = self._move(run, "done")
        return await self._finish(run, probe)

    # ------------------------------------------------------------------ rollback
    async def _needs_restore(self, run: UpdateRun, migrated: bool) -> bool:
        """After a failed ``migrate``: Alembic on Postgres runs the whole upgrade in one
        transaction, so a failed run leaves the old head and a finished one the new head;
        both are fine for the old code (expand-only) and keep every write made since the
        snapshot (refresh-token rotations, sign-ins, panel changes). Only a database at
        another or an unreadable revision (a non-transactional step half done) is
        restored, accepting the loss of what was written after the snapshot."""
        if migrated:
            return False
        try:
            head = await self.migrator.current_head()
        except Exception:
            head = None
        return head not in (run.from_head, run.to_head)

    def _count(self, run: UpdateRun, release_fault: bool) -> bool:
        """Count this rollback against the release; True when it is now marked bad."""
        if release_fault:
            return True
        if run.failed_phase not in COUNTED_PHASES:
            return False  # nothing had changed yet (disk, registry): not its fault
        n = self.state.attempts.get(run.to_seq, 0) + 1
        self._update(attempts={**self.state.attempts, run.to_seq: n})
        return n >= MAX_ATTEMPTS

    async def _rollback(self, run: UpdateRun, error: str, probe: HealthProbe | None, *,
                        release_fault: bool = False, migrated: bool = False) -> UpdateRun:
        """From the phase ``run`` is in, to ``rolled_back`` or ``failed``."""
        if run.phase == "migrate" and await self._needs_restore(run, migrated):
            run = self._move(run, "restore_db", error=error)
        if run.phase == "restore_db":
            try:
                if run.snapshot_id is None:
                    raise StepFailed("no pre-update snapshot to restore")
                await self.snapshots.restore(run.snapshot_id)
            except Exception as exc:
                return self._failed(run, f"{error}; database restore: {_err(exc)}")
            run = self._move(run, "rollback", error=error)
        elif run.phase != "rollback":
            run = self._move(run, "rollback", error=error)
        plan = rollback_plan(run, release_fault=release_fault)
        if self._count(run, plan.mark_bad):
            self._update(bad_seqs=self.state.bad_seqs | {run.to_seq})
            if self.host is not None:  # the rest of the host skips it (canary)
                try:
                    self.host.mark_bad(run.to_seq, f"{run.failed_phase}: {error}")
                except OSError:
                    log.warning("could not mark the release bad for the host")
        try:
            await self.stack.up(deployable(plan.redeploy_images),
                                recreate_vaultd=plan.recreate_vaultd,
                                unpin=sorted(plan.unpin - {SELF_COMPONENT}))
            await self.ops.resume_services()
            if probe is None or probe.static_token is None:
                probe = await self.ops.prepare_health()
            report = await self.ops.health_gate(probe).run()
            if not report.ok:
                raise StepFailed("the previous version is not healthy either: "
                                 + ", ".join(report.failed()))
            await self.stack.set_maintenance(Maintenance(on=False))
        except Exception as exc:
            return self._failed(run, f"{error}; rollback: {_err(exc)}")
        return self._move(run, "rolled_back", error=error)

    def _failed(self, run: UpdateRun, error: str) -> UpdateRun:
        """Maintenance stays on: the owner decides (``selfmcp-updater resume``)."""
        log.error("update rollback failed; maintenance stays on")
        return self._move(run, "failed", error=error[:ERROR_CHARS])

    async def _finish(self, run: UpdateRun, probe: HealthProbe | None) -> CheckOutcome:
        if probe is not None:
            try:
                await self.ops.cleanup_health(probe)
            except Exception:
                log.warning("health grants not revoked (they expire in a day)")
        recorded = await self._record(run)
        st = self.state
        if not recorded and run.id not in st.unrecorded:
            st = replace(st, unrecorded=(*st.unrecorded, run.id))
        if run.phase in ("done", "rolled_back"):
            st = st.finish_run()
        if st is not self.state:
            self._save(st)
        if run.phase == "done":
            return CheckOutcome("done", f"updated to {run.to_version}", run.to_seq, run)
        if run.phase == "rolled_back":
            return CheckOutcome("rolled_back", f"update to {run.to_version} failed at "
                                f"{run.failed_phase} and was rolled back: {run.error}",
                                run.to_seq, run)
        return CheckOutcome("failed", f"update to {run.to_version} failed and the rollback "
                            f"did not finish: {run.error}", run.to_seq, run)

    # ------------------------------------------------------------------ history copy
    async def _record(self, run: UpdateRun, *, tries: int = RECORD_TRIES) -> bool:
        """Copy a finished run into ``update_run``; the app may still be settling after
        maintenance, so a failed exec is retried a few times."""
        for n in range(tries):
            try:
                await self.ops.record(UpdateHistoryRow.of(run))
                return True
            except Exception:
                if n + 1 < tries:
                    await asyncio.sleep(self.record_retry_s * (n + 1))
        log.warning("update history row not written; retried at the next check")
        return False

    async def deliver_records(self) -> int:
        """Send the history rows a past run could not deliver (one try each); returns how
        many are still waiting. Ids no longer in the state file are dropped."""
        st = self.state
        if not st.unrecorded:
            return 0
        runs = {r.id: r for r in (st.run, *st.history)
                if r is not None and r.phase in TERMINAL}
        left = tuple([i for i in st.unrecorded if i in runs
                      and not await self._record(runs[i], tries=1)])
        if left != self.state.unrecorded:
            self._update(unrecorded=left)
        return len(left)

    # ------------------------------------------------------------------ after a crash
    async def recover(self) -> CheckOutcome:
        """A run left unfinished (the updater restarted mid-update): finish ``finishing``,
        roll back everything else. A ``failed`` run waits for ``resume``."""
        run = self.state.run
        if run is not None and run.phase in ("done", "rolled_back"):
            return await self._finish(run, None)  # stopped before archiving: copy + archive
        if run is None or run.phase in TERMINAL:
            return CheckOutcome("up_to_date", "nothing to recover")
        if run.phase == "finishing":
            self._adopt_installed(run)
            await self.stack.set_maintenance(Maintenance(on=False))
            return await self._finish(self._move(run, "done"), None)
        error = run.error or f"the updater stopped during {run.phase}"
        return await self._finish(await self._rollback(run, error, None), None)

    def _adopt_installed(self, run: UpdateRun) -> None:
        """Idempotent: a ``finishing`` run whose install record is missing (a state file
        written before ADR 0084) records the run's target as installed. Its expiry and a
        rotated key are not in the run; the next check of re-signed metadata sets the
        expiry again."""
        s = self.state
        if s.installed.seq == run.to_seq:
            return
        log.warning("finishing run without its install record; taking it from the run")
        self._update(
            installed=InstalledRelease(version=run.to_version, seq=run.to_seq,
                                       migration_head=run.to_head,
                                       images=dict(run.to_images), channel=s.channel),
            installed_expires_at=None, last_reject=None,
            attempts={k: v for k, v in s.attempts.items() if k != run.to_seq})

    async def resume(self) -> CheckOutcome:
        """Owner command after a failed rollback: try the rollback again."""
        run = self.state.run
        if run is None or run.phase != "failed":
            return CheckOutcome("up_to_date", "no failed update to resume")
        if run.failed_phase in ("migrate", "restore_db") and run.snapshot_id and \
                await self._needs_restore(run, False):
            # the restore itself failed last time: try it again before redeploying
            try:
                await self.snapshots.restore(run.snapshot_id)
            except Exception as exc:
                err = f"{run.error}; database restore: {_err(exc)}"[:ERROR_CHARS]
                self._update(run=replace(run, error=err))
                return CheckOutcome("failed", f"the database restore failed again: {err}",
                                    run.to_seq, self.state.run)
        run = self._move(run, "rollback")
        return await self._finish(await self._rollback(run, run.error or "resumed", None),
                                  None)
