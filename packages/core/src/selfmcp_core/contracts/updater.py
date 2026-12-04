"""Updater state machine, maintenance mode, health gate and rollback rule
(PLAN M6; ARCH §14.1, O17; ADR 0074).

Pure: the phases, which moves are legal, what a rollback does, the persisted state
document and the ports the updater drives. The driver (``packages/updater``) owns the
I/O. Its state lives in a JSON file on the updater's own volume, not in Postgres, so a
``pg_restore`` during a rollback cannot erase the record of the run that caused it; the
panel's history table ``update_run`` is a copy written after each run.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.releases import (
    CHANNELS,
    Channel,
    InstalledRelease,
    RejectReason,
)

UPDATER_STATE_SCHEMA = "selfmcp.updater-state/v1"
UPDATER_STATE_FILE = "updater/state.json"  # under the updater's data volume
HISTORY_KEEP = 20

Phase = Literal[
    "idle", "checking", "waiting",
    # the apply sequence (ARCH §14.1 O17), in order
    "maintenance", "snapshot", "pull", "migrate", "up", "health", "finishing", "done",
    # failure paths
    "restore_db", "rollback", "rolled_back", "failed",
]
APPLY_ORDER: tuple[Phase, ...] = (
    "maintenance", "snapshot", "pull", "migrate", "up", "health", "finishing", "done")
TERMINAL: frozenset[Phase] = frozenset({"done", "rolled_back", "failed"})

TRANSITIONS: Mapping[Phase, frozenset[Phase]] = {
    "idle": frozenset({"checking"}),
    "checking": frozenset({"idle", "waiting", "maintenance"}),
    "waiting": frozenset({"checking", "maintenance", "idle"}),
    "maintenance": frozenset({"snapshot", "rollback"}),
    "snapshot": frozenset({"pull", "rollback"}),
    "pull": frozenset({"migrate", "rollback"}),
    # a failed migration restores the database only when it left it neither at the old
    # nor at the new head (ADR 0081 #2): Postgres rolls a failed Alembic run back itself
    "migrate": frozenset({"up", "restore_db", "rollback"}),
    "up": frozenset({"health", "rollback"}),
    "health": frozenset({"finishing", "rollback"}),
    "finishing": frozenset({"done"}),
    "restore_db": frozenset({"rollback", "failed"}),
    "rollback": frozenset({"rolled_back", "failed"}),
    "done": frozenset({"idle"}),
    "rolled_back": frozenset({"idle"}),
    # "failed" leaves maintenance on and needs the owner (`selfmcp update --resume`)
    "failed": frozenset({"rollback"}),
}


class IllegalTransition(RuntimeError):
    pass


# ------------------------------------------------------------------ maintenance mode

MAINTENANCE_SETTING_KEY = "maintenance"  # settings(key, value_json), read by the app
MAINTENANCE_RETRY_AFTER = timedelta(minutes=2)
MAINTENANCE_MESSAGE = "SelfMCP is updating, try again in 2 min"
# Stopped for the whole apply sequence: the worker and every connector runner (on-demand
# and service), so nothing writes while the snapshot is taken.
STOP_DURING_UPDATE: tuple[str, ...] = ("worker", "connector-runners")


@dataclass(frozen=True)
class Maintenance:
    on: bool
    reason: Literal["update", "restore", "import"] | None = None
    since: datetime | None = None
    retry_after_s: int = int(MAINTENANCE_RETRY_AFTER.total_seconds())

    def to_json(self) -> dict[str, Any]:
        return {"on": self.on, "reason": self.reason,
                "since": self.since.isoformat() if self.since else None,
                "retry_after_s": self.retry_after_s}

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> Maintenance:
        if not data or not data.get("on"):
            return cls(on=False)
        since = data.get("since")
        return cls(on=True, reason=data.get("reason"),
                   since=datetime.fromisoformat(since) if isinstance(since, str) else None,
                   retry_after_s=int(data.get("retry_after_s") or 120))


def maintenance_tool_error(m: Maintenance) -> dict[str, Any]:
    """What the MCP front returns for every tool call while ``m.on`` (retryable)."""
    return {"error": "maintenance", "retryable": True, "retry_after_s": m.retry_after_s,
            "message": MAINTENANCE_MESSAGE}


# ------------------------------------------------------------------ health gate

HEALTH_TIMEOUT = timedelta(seconds=120)
HealthCheckName = Literal[
    "healthz",  # GET /healthz
    "discover",  # internal server/discover
    "tools_list",  # tools/list with a service token
    "oauth_refresh",  # one refresh-token rotation with the updater's test client
    "service_connectors",  # every service connector that ran before is `running` again
    "vaultd",  # vaultd answers status as it did before (ADR 0081 #4)
]
HEALTH_CHECKS: tuple[HealthCheckName, ...] = (
    "healthz", "discover", "tools_list", "oauth_refresh", "service_connectors", "vaultd")


@dataclass(frozen=True)
class HealthResult:
    name: HealthCheckName
    ok: bool
    detail: str = ""  # scrubbed, plain text


@dataclass(frozen=True)
class HealthReport:
    results: tuple[HealthResult, ...]
    elapsed_s: float

    @property
    def ok(self) -> bool:
        names = {r.name for r in self.results if r.ok}
        return names >= set(HEALTH_CHECKS) and self.elapsed_s <= HEALTH_TIMEOUT.seconds

    def failed(self) -> list[HealthCheckName]:
        good = {r.name for r in self.results if r.ok}
        return [n for n in HEALTH_CHECKS if n not in good]


# ------------------------------------------------------------------ one run

@dataclass(frozen=True)
class UpdateRun:
    id: str
    from_version: str
    from_seq: int
    from_images: Mapping[str, str]
    from_head: str
    to_version: str
    to_seq: int
    to_images: Mapping[str, str]
    to_head: str
    started_at: datetime
    phase: Phase = "maintenance"
    failed_phase: Phase | None = None
    snapshot_id: str | None = None  # the pre-update pg_dump (ADR 0076)
    error: str | None = None  # scrubbed, plain text
    finished_at: datetime | None = None
    steps: tuple[tuple[Phase, datetime], ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id, "from_version": self.from_version, "from_seq": self.from_seq,
            "from_images": dict(self.from_images), "from_head": self.from_head,
            "to_version": self.to_version, "to_seq": self.to_seq,
            "to_images": dict(self.to_images), "to_head": self.to_head,
            "started_at": self.started_at.isoformat(), "phase": self.phase,
            "failed_phase": self.failed_phase, "snapshot_id": self.snapshot_id,
            "error": self.error,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "steps": [[p, t.isoformat()] for p, t in self.steps]}

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> UpdateRun:
        fin = d.get("finished_at")
        return cls(
            id=d["id"], from_version=d["from_version"], from_seq=int(d["from_seq"]),
            from_images=dict(d["from_images"]), from_head=d["from_head"],
            to_version=d["to_version"], to_seq=int(d["to_seq"]),
            to_images=dict(d["to_images"]), to_head=d["to_head"],
            started_at=datetime.fromisoformat(d["started_at"]), phase=d["phase"],
            failed_phase=d.get("failed_phase"), snapshot_id=d.get("snapshot_id"),
            error=d.get("error"),
            finished_at=datetime.fromisoformat(fin) if fin else None,
            steps=tuple((p, datetime.fromisoformat(t)) for p, t in d.get("steps", ())))


def advance(run: UpdateRun, to: Phase, now: datetime, *, error: str | None = None,
            snapshot_id: str | None = None) -> UpdateRun:
    """The only way a run moves. Entering a failure path records where it failed."""
    if to not in TRANSITIONS[run.phase]:
        raise IllegalTransition(f"{run.phase} -> {to}")
    failed_phase = run.failed_phase
    if to in ("rollback", "restore_db") and failed_phase is None:
        failed_phase = run.phase
    if to == "failed" and failed_phase is None:
        failed_phase = run.phase
    return replace(
        run, phase=to, failed_phase=failed_phase, error=error or run.error,
        snapshot_id=snapshot_id or run.snapshot_id,
        finished_at=now if to in TERMINAL else run.finished_at,
        steps=(*run.steps, (to, now)))


@dataclass(frozen=True)
class RollbackPlan:
    redeploy_images: Mapping[str, str]  # the previous digests, all components
    restore_db: bool  # the run went through restore_db (a half-applied migration only)
    recreate_vaultd: bool  # only when vaultd's digest changed and new containers started
    mark_bad: bool  # the release's own code failed (ADR 0081 #3), not the environment
    unpin: frozenset[str] = frozenset()  # components the release added: pins removed
    leave_maintenance: bool = True


_STARTED_NEW: frozenset[Phase] = frozenset({"up", "health"})
# Rollbacks of one release after something changed (migrate/up/health) that were not
# proven to be its fault; at this count it is marked bad anyway (ADR 0081 #3).
MAX_ATTEMPTS = 3
COUNTED_PHASES: frozenset[Phase] = frozenset({"migrate", "up", "health"})


def rollback_plan(run: UpdateRun, *, release_fault: bool = False) -> RollbackPlan:
    """``release_fault`` is the driver's evidence (its own containers failed health or
    exited, a migration of its own failed, not expand-only); a compose or daemon error
    is not, so one bad night never blocks a release for good."""
    where = run.failed_phase
    if where is None:
        raise ValueError("rollback_plan needs a run that failed")
    vaultd_changed = run.from_images.get("vaultd") != run.to_images.get("vaultd")
    return RollbackPlan(
        redeploy_images=dict(run.from_images),
        restore_db=any(p == "restore_db" for p, _ in run.steps),
        recreate_vaultd=vaultd_changed and where in _STARTED_NEW,
        mark_bad=release_fault,
        unpin=frozenset(run.to_images) - frozenset(run.from_images))


# ------------------------------------------------------------------ persisted state

def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


@dataclass(frozen=True)
class Pending:
    seq: int
    version: str
    apply_at: datetime | None
    reason: str  # "lag" | "window" | "held"


@dataclass(frozen=True)
class UpdaterState:
    installed: InstalledRelease
    trusted_key: str  # minisign public key text (KeyRing.current)
    channel: Channel = "stable"
    held: bool = False
    bad_seqs: frozenset[int] = frozenset()
    pending: Pending | None = None
    last_check_at: datetime | None = None
    last_reject: tuple[RejectReason, str] | None = None
    run: UpdateRun | None = None
    history: tuple[UpdateRun, ...] = ()
    attempts: Mapping[int, int] = field(default_factory=dict)  # seq -> counted rollbacks
    installed_expires_at: datetime | None = None  # of the newest verified installed seq
    last_verified_at: datetime | None = None  # last fetch that verified and was fresh
    # finished runs whose ``update_run`` copy (``AppOps.record``) has not been delivered
    # yet; retried at each check (the app upserts by run id, so a re-send is harmless)
    unrecorded: tuple[str, ...] = ()

    def frozen(self, now: datetime) -> bool:
        """Metadata is stale: the installed release's ``expires_at`` passed and no fresh
        signed metadata arrived since (feed blocked, dead mirror or a freeze attack)."""
        return self.installed_expires_at is not None and now >= self.installed_expires_at

    def finish_run(self) -> UpdaterState:
        if self.run is None or self.run.phase not in TERMINAL:
            raise IllegalTransition("no finished run to archive")
        hist = (self.run, *self.history)[:HISTORY_KEEP]
        return replace(self, run=None, history=hist)

    def to_json(self) -> dict[str, Any]:
        i = self.installed
        return {
            "schema": UPDATER_STATE_SCHEMA,
            "installed": {"version": i.version, "seq": i.seq, "migration_head":
                          i.migration_head, "images": dict(i.images), "channel": i.channel},
            "trusted_key": self.trusted_key, "channel": self.channel, "held": self.held,
            "bad_seqs": sorted(self.bad_seqs),
            "pending": None if self.pending is None else {
                "seq": self.pending.seq, "version": self.pending.version,
                "apply_at": self.pending.apply_at.isoformat() if self.pending.apply_at
                else None, "reason": self.pending.reason},
            "last_check_at": self.last_check_at.isoformat() if self.last_check_at else None,
            "last_reject": list(self.last_reject) if self.last_reject else None,
            "run": self.run.to_json() if self.run else None,
            "history": [r.to_json() for r in self.history],
            "attempts": {str(k): v for k, v in sorted(self.attempts.items())},
            "installed_expires_at": _iso(self.installed_expires_at),
            "last_verified_at": _iso(self.last_verified_at),
            "unrecorded": list(self.unrecorded)}

    def dumps(self) -> str:
        return json.dumps(self.to_json(), sort_keys=True, indent=1)

    @classmethod
    def loads(cls, text: str) -> UpdaterState:
        d = json.loads(text)
        if d.get("schema") != UPDATER_STATE_SCHEMA:
            raise ValueError("not a selfmcp.updater-state/v1 document")
        i = d["installed"]
        p = d.get("pending")
        ch = d.get("channel", "stable")
        if ch not in CHANNELS:
            raise ValueError("bad channel")
        lc, lr = d.get("last_check_at"), d.get("last_reject")
        ie, lv = d.get("installed_expires_at"), d.get("last_verified_at")
        return cls(
            installed=InstalledRelease(version=i["version"], seq=int(i["seq"]),
                                       migration_head=i["migration_head"],
                                       images=dict(i["images"]), channel=i["channel"]),
            trusted_key=d["trusted_key"], channel=ch, held=bool(d.get("held")),
            bad_seqs=frozenset(int(x) for x in d.get("bad_seqs", ())),
            pending=None if not p else Pending(
                seq=int(p["seq"]), version=p["version"],
                apply_at=datetime.fromisoformat(p["apply_at"]) if p.get("apply_at")
                else None, reason=p["reason"]),
            last_check_at=datetime.fromisoformat(lc) if lc else None,
            last_reject=(lr[0], lr[1]) if lr else None,
            run=UpdateRun.from_json(d["run"]) if d.get("run") else None,
            history=tuple(UpdateRun.from_json(r) for r in d.get("history", ())),
            attempts={int(k): int(v) for k, v in (d.get("attempts") or {}).items()},
            installed_expires_at=datetime.fromisoformat(ie) if ie else None,
            last_verified_at=datetime.fromisoformat(lv) if lv else None,
            unrecorded=tuple(str(x) for x in d.get("unrecorded") or ()))


# ------------------------------------------------------------------ ports the driver uses

class ReleaseFeed(Protocol):
    async def fetch(self, channel: Channel) -> tuple[bytes, str]:
        """``(release.json bytes, minisign signature text)``; size caps are the caller's."""


class StackControl(Protocol):
    async def set_maintenance(self, m: Maintenance) -> None: ...
    async def stop_for_update(self) -> None:
        """Stop the worker and every connector runner (``STOP_DURING_UPDATE``)."""
    async def pull(self, images: Mapping[str, str]) -> None: ...
    async def up(self, images: Mapping[str, str], *, recreate_vaultd: bool,
                 unpin: Collection[str] = ()) -> None:
        """Pin ``images``, drop the pins of ``unpin`` (a rollback of a release that added
        components), recreate and start every service but the updater."""
    async def running_images(self) -> Mapping[str, str]: ...


class DbSnapshots(Protocol):
    async def dump(self, label: str) -> str:
        """``pg_dump`` into the restic repo (or a local encrypted file when backups are
        off, S9); returns the snapshot id."""
    async def restore(self, snapshot_id: str) -> None: ...


class Migrator(Protocol):
    async def expand_only_violations(self, image: str, from_head: str) -> Sequence[str]:
        """Run the new app image's expand-only check over revisions after ``from_head``
        (``selfmcp db expand-check --from``); empty = safe to roll back without restore."""
    async def upgrade(self, image: str, head: str) -> None: ...
    async def current_head(self) -> str | None:
        """The database's Alembic revision; ``None`` when it cannot be read."""


class HealthGate(Protocol):
    async def run(self, budget: timedelta = HEALTH_TIMEOUT) -> HealthReport: ...


class UpdaterStore(Protocol):
    def load(self) -> UpdaterState | None: ...
    def save(self, state: UpdaterState) -> None:
        """Atomic replace (write temp, fsync, rename) on the updater volume."""


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class UpdateHistoryRow:
    """What ``update_run`` (panel history) stores per finished run."""

    id: str
    from_version: str
    to_version: str
    to_seq: int
    outcome: Literal["done", "rolled_back", "failed"]
    failed_phase: str | None
    started_at: datetime
    finished_at: datetime
    error: str | None = None
    steps: Sequence[tuple[str, str]] = field(default_factory=tuple)

    @classmethod
    def of(cls, run: UpdateRun) -> UpdateHistoryRow:
        if run.phase not in TERMINAL or run.finished_at is None:
            raise ValueError("run is not finished")
        return cls(id=run.id, from_version=run.from_version, to_version=run.to_version,
                   to_seq=run.to_seq, outcome=run.phase,  # type: ignore[arg-type]
                   failed_phase=run.failed_phase, started_at=run.started_at,
                   finished_at=run.finished_at, error=run.error,
                   steps=tuple((p, t.isoformat()) for p, t in run.steps))
