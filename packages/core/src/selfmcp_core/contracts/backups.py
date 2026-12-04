"""Backups (restic) and restore: targets, what is backed up, retention, runs, and the
restore order shared with ``selfmcp import`` (PLAN M6; ARCH §14.2, O27, S24; ADR 0074).

Pure. The backup target and its sealed credentials are chosen once in the installer
(``/setup/api/backup``, ADR 0071/0072: kinds and field names below mirror that form);
restic runs in the updater image. Credentials reach restic only as environment
variables of its own process, never as arguments.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, Protocol

BackupKind = Literal["s3", "b2", "r2", "sftp", "none"]
BACKUP_KINDS: tuple[BackupKind, ...] = ("s3", "b2", "r2", "sftp", "none")
# kind: (required settings, required secrets). Must equal the setup API's form.
BACKUP_FIELDS: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "s3": (("bucket", "access_key_id"), ("secret_access_key",)),
    "b2": (("bucket", "key_id"), ("application_key",)),
    "r2": (("account_id", "bucket", "access_key_id"), ("secret_access_key",)),
    "sftp": (("host", "user", "path"), ()),
}
DEFAULT_S3_ENDPOINT = "https://s3.amazonaws.com"
SCHEDULE = time(2, 30)  # nightly, server-local
CHECK_EVERY = timedelta(days=7)
CHECK_SUBSET = "5%"  # `restic check --read-data-subset=5%`
BACKUP_TAG = "selfmcp"


class TargetError(ValueError):
    pass


@dataclass(frozen=True)
class BackupTarget:
    kind: BackupKind
    settings: Mapping[str, str]

    @property
    def enabled(self) -> bool:
        return self.kind != "none"

    def repository(self) -> str:
        """The restic repository string (no credentials in it)."""
        s = self.settings
        need = BACKUP_FIELDS.get(self.kind, ((), ()))[0]
        if missing := [k for k in need if not s.get(k)]:
            raise TargetError("missing: " + ", ".join(missing))
        if self.kind == "s3":
            ep = s.get("endpoint") or DEFAULT_S3_ENDPOINT
            if not ep.startswith("https://"):
                raise TargetError("the endpoint must be an https:// address")
            return f"s3:{ep.rstrip('/')}/{s['bucket']}/selfmcp"
        if self.kind == "r2":
            return (f"s3:https://{s['account_id']}.r2.cloudflarestorage.com/"
                    f"{s['bucket']}/selfmcp")
        if self.kind == "b2":
            return f"b2:{s['bucket']}:selfmcp"
        if self.kind == "sftp":
            path = s["path"] if s["path"].startswith("/") else "/" + s["path"]
            return f"sftp:{s['user']}@{s['host']}:{path.rstrip('/')}/selfmcp"
        raise TargetError("no backup target")

    def env_names(self) -> Mapping[str, str]:
        """secret field -> environment variable restic reads it from."""
        if self.kind in ("s3", "r2"):
            return {"access_key_id": "AWS_ACCESS_KEY_ID",
                    "secret_access_key": "AWS_SECRET_ACCESS_KEY"}
        if self.kind == "b2":
            return {"key_id": "B2_ACCOUNT_ID", "application_key": "B2_ACCOUNT_KEY"}
        return {}


RESTIC_PASSWORD_ENV = "RESTIC_PASSWORD"  # noqa: S105 - env var name; value sealed by server key


def cleanup_allowed(target: BackupTarget | None, verified_at: object | None = None) -> bool:
    """O27: local cleanup (installer Trash step) needs a backup that actually ran: a target
    is set **and** a backup succeeded (``verified_at`` in the setup state, ADR 0078). A
    target alone protects nothing until the backup job runs; "no backups" is an explicit
    choice that keeps cleanup disabled."""
    return target is not None and target.enabled and verified_at is not None


# ------------------------------------------------------------------ what is backed up

SourceKind = Literal["dir", "pg_dump", "file"]


@dataclass(frozen=True)
class BackupSource:
    name: str
    kind: SourceKind
    path: str  # relative to the data dir; for pg_dump the name of the dump file
    required: bool = True  # a missing required path fails the run
    opt_in: bool = False  # only when the owner turned it on (files)


# Order = restore order inside the data dir. ``server.key`` is never stored plain: only
# ``server.key.wrapped`` goes into a backup, sealed by vaultd under the vault key VK (S24;
# ADR 0074 #4: VK, not RK, because the server never holds the phrase after setup and VK is
# reachable from both the password and the recovery phrase).
BACKUP_SOURCES: tuple[BackupSource, ...] = (
    BackupSource("pg_dump", "pg_dump", "backup/db.dump"),  # full dump incl. vault tables
    BackupSource("notes", "dir", "notes"),  # the git repo, history included
    # ADR 0078: optional where nothing writes the folder until the owner uses it
    BackupSource("skills", "dir", "skills", required=False),
    BackupSource("profile", "dir", "profile", required=False),
    BackupSource("files", "dir", "files", required=False, opt_in=True),
    BackupSource("vault_blobs", "dir", "vault", required=False),
    BackupSource("config", "dir", "config", required=False),
    # setup choices (backup target, sealed by the app key) and the owner's git remote
    # bookkeeping (ADR 0078)
    BackupSource("setup", "dir", "setup", required=False),
    BackupSource("notes_git", "dir", "notes-git", required=False),
    # vaultd's server.key and the app's key files, sealed together under VK (ADR 0078)
    BackupSource("server_key_wrapped", "file", "secrets/server.key.wrapped"),
    BackupSource("connector_sources", "dir", "connectors/sources", required=False),
    # volumes of connectors whose manifest says `backup: true` (one dir per volume)
    BackupSource("connector_volumes", "dir", "connectors/volumes", required=False),
    # outbox send ledger (ADR 0041 #3): without it a restore can resend a sent draft
    BackupSource("outbox_sent", "dir", "outbox/sent"),
)
NEVER_BACKED_UP: tuple[str, ...] = (
    "secrets/server.key",  # plain server key (only the VK-wrapped copy above)
    "vaultd.sock", "tmp", "cache", "backup/staging")


def sources_for(files_opt_in: bool) -> tuple[BackupSource, ...]:
    return tuple(s for s in BACKUP_SOURCES if not s.opt_in or files_opt_in)


@dataclass(frozen=True)
class Retention:
    daily: int = 7
    weekly: int = 4
    monthly: int = 6

    def forget_args(self) -> tuple[str, ...]:
        return ("--keep-daily", str(self.daily), "--keep-weekly", str(self.weekly),
                "--keep-monthly", str(self.monthly), "--tag", BACKUP_TAG, "--prune")


RETENTION = Retention()

# ------------------------------------------------------------------ runs

RunKind = Literal["backup", "check", "forget", "restore"]
RunState = Literal["running", "ok", "failed", "skipped"]


@dataclass(frozen=True)
class Snapshot:
    id: str
    time: datetime
    tags: tuple[str, ...]
    paths: tuple[str, ...]
    app_version: str | None = None
    migration_head: str | None = None


@dataclass(frozen=True)
class BackupRun:
    id: str
    kind: RunKind
    started_at: datetime
    state: RunState = "running"
    finished_at: datetime | None = None
    snapshot_id: str | None = None
    bytes_added: int | None = None
    sources: tuple[str, ...] = ()
    error: str | None = None  # scrubbed, plain text


def snapshot_tags(app_version: str, migration_head: str) -> tuple[str, ...]:
    return (BACKUP_TAG, f"version={app_version}", f"head={migration_head}")


class BackupRepo(Protocol):
    """restic behind a port. Every call is bounded by the caller's timeout."""

    async def init_if_missing(self) -> bool: ...
    async def backup(self, paths: Sequence[str], tags: Sequence[str]) -> Snapshot: ...
    async def snapshots(self) -> Sequence[Snapshot]: ...
    async def restore(self, snapshot_id: str, into: str) -> None: ...
    async def forget(self, retention: Retention) -> Sequence[str]: ...
    async def check(self, subset: str = CHECK_SUBSET) -> bool: ...


class PgDumper(Protocol):
    async def dump(self, out_path: str) -> int:
        """``pg_dump -Fc`` as the database owner; returns bytes written."""
    async def restore(self, dump_path: str) -> str | None:
        """Load the dump in place of the stopped stack's database; returns the name the
        previous database is kept under, if any (never dropped, ADR 0079)."""


# ------------------------------------------------------------------ restore / import order

RestoreStep = Literal[
    "fetch",  # restic restore, or read the export archive
    "verify",  # snapshot tags / archive manifest hashes, migration head <= release head
    "stop",  # maintenance on, everything but Postgres stopped
    "files",  # data dir contents (never over a non-empty dir: that one goes to Trash/aside)
    "database",  # pg_restore (backup) or table-policy load (import)
    "migrate",  # app migrate to the running release's head (expand-only)
    "vault_unlock",  # password or recovery phrase
    "server_key",  # vaultd unwraps server.key.wrapped with VK
    "hostname",  # change-hostname flow when the host differs (ARCH §13.4)
    "connectors",  # reinstall from pinned artifacts (manifest digests)
    "up",
    "health",
]
RESTORE_ORDER: tuple[RestoreStep, ...] = (
    "fetch", "verify", "stop", "files", "database", "migrate", "vault_unlock",
    "server_key", "hostname", "connectors", "up", "health")


def check_restore_order(done: Sequence[RestoreStep]) -> None:
    """Steps run in ``RESTORE_ORDER``; resuming repeats none and skips none."""
    if tuple(done) != RESTORE_ORDER[:len(done)]:
        raise ValueError("restore steps out of order")
