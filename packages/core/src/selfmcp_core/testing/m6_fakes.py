"""In-memory fakes of the M6 contracts (ADR 0074): release feed and signatures, the
updater's ports (stack, DB snapshots, migrator, health gate, state store), restic, pg_dump
and the statistics relay's collector.

They model *policy* and record what was asked, with switches to fail any step, so the
updater driver, backup jobs and the relay can be built against them. The fake signature
is keyed BLAKE2b in minisign's text format: it binds payload, key id and key like the real
one, but it is not a signature; ``selfmcp_updater.testing`` signs with a real throwaway
Ed25519 key generated at test time.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from selfmcp_core.contracts.backups import Retention, Snapshot
from selfmcp_core.contracts.releases import (
    BadSignature,
    Channel,
    PublicKey,
    Release,
    Signature,
    global_message,
    parse_signature,
    signature_text,
    signed_digest,
)
from selfmcp_core.contracts.stats import StatsPayload, parse_relay_body
from selfmcp_core.contracts.updater import (
    HEALTH_CHECKS,
    HealthReport,
    HealthResult,
    Maintenance,
    UpdaterState,
)

# ------------------------------------------------------------------ releases


def fake_key(seed: str = "k1") -> PublicKey:
    h = hashlib.sha256(seed.encode()).digest()
    return PublicKey(key_id=h[:8], key=h)


def _mac(key: PublicKey, msg: bytes) -> bytes:
    return hashlib.blake2b(msg, key=key.key, digest_size=64).digest()


def fake_sign(payload: bytes, key: PublicKey, trusted_comment: str = "fake") -> str:
    sig = _mac(key, signed_digest(payload))
    glob = _mac(key, sig + trusted_comment.encode())
    return signature_text(key.key_id, sig, trusted_comment, glob)


class FakeVerifier:
    def verify(self, payload: bytes, signature: str, key: PublicKey) -> Signature:
        s = parse_signature(signature)
        if s.key_id != key.key_id:
            raise BadSignature("signed by another key")
        if s.signature != _mac(key, signed_digest(payload)) or \
                s.global_signature != _mac(key, global_message(s)):
            raise BadSignature("signature does not match")
        return s


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def images_for(version: str, components: Sequence[str] = (
        "app", "vaultd", "orchestrator", "updater")) -> dict[str, str]:
    return {c: f"ghcr.io/selfmcp-test/{c}@sha256:{_digest(c + version)}" for c in components}


def release(seq: int = 2, *, version: str | None = None, channel: Channel = "stable",
            published_at: datetime | None = None, valid_for: timedelta = timedelta(days=14),
            migration_head: str = "0010_m6_ops_history", min_from: int = 0,
            images: Mapping[str, str] | None = None, next_key: str | None = None,
            changelog: str = "") -> Release:
    v = version or f"0.{seq}.0"
    pub = published_at or datetime(2026, 1, 1, tzinfo=UTC)
    return Release(version=v, seq=seq, channel=channel, published_at=pub,
                   expires_at=pub + valid_for, migration_head=migration_head,
                   min_from=min_from, images=dict(images or images_for(v)),
                   changelog=changelog, next_key=next_key)


@dataclass
class FakeReleaseFeed:
    """Serves whatever was published last per channel; ``tamper`` flips one byte."""

    published: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    fetches: int = 0
    fail: bool = False

    def publish(self, rel: Release, key: PublicKey, *, tamper: bool = False) -> None:
        raw = rel.to_bytes()
        sig = fake_sign(raw, key)
        if tamper:
            raw = raw.replace(b'"seq"', b'"seq" ', 1)
        self.published[rel.channel] = (raw, sig)

    async def fetch(self, channel: Channel) -> tuple[bytes, str]:
        self.fetches += 1
        if self.fail or channel not in self.published:
            raise ConnectionError("release feed unreachable")
        return self.published[channel]


# ------------------------------------------------------------------ updater ports


@dataclass
class FakeStack:
    """Docker compose stand-in: what runs, what was asked, failures on demand."""

    running: dict[str, str] = field(default_factory=dict)
    maintenance: Maintenance = field(default_factory=lambda: Maintenance(on=False))
    stopped_for_update: bool = False
    fail_pull: bool = False
    fail_up: bool = False
    calls: list[str] = field(default_factory=list)
    vaultd_recreated: int = 0
    unpinned: list[str] = field(default_factory=list)

    async def set_maintenance(self, m: Maintenance) -> None:
        self.calls.append(f"maintenance:{'on' if m.on else 'off'}")
        self.maintenance = m

    async def stop_for_update(self) -> None:
        self.calls.append("stop")
        self.stopped_for_update = True

    async def pull(self, images: Mapping[str, str]) -> None:
        self.calls.append("pull")
        if self.fail_pull:
            raise RuntimeError("registry unreachable")

    async def up(self, images: Mapping[str, str], *, recreate_vaultd: bool,
                 unpin: Collection[str] = ()) -> None:
        self.calls.append("up")
        self.unpinned = sorted(unpin)
        if self.fail_up:
            raise RuntimeError("container exited")
        if recreate_vaultd or images.get("vaultd") != self.running.get("vaultd"):
            self.vaultd_recreated += 1
        self.running = dict(images)
        self.stopped_for_update = False

    async def running_images(self) -> Mapping[str, str]:
        return dict(self.running)


@dataclass
class FakeDbSnapshots:
    """Holds a copy of the fake database (a dict) per snapshot id."""

    db: dict[str, object] = field(default_factory=dict)
    snapshots: dict[str, dict[str, object]] = field(default_factory=dict)
    restored: list[str] = field(default_factory=list)
    fail_dump: bool = False

    async def dump(self, label: str) -> str:
        if self.fail_dump:
            raise OSError("no space left on device")
        sid = f"snap-{len(self.snapshots) + 1}"
        self.snapshots[sid] = dict(self.db)
        return sid

    async def restore(self, snapshot_id: str) -> None:
        self.db.clear()
        self.db.update(self.snapshots[snapshot_id])
        self.restored.append(snapshot_id)


@dataclass
class FakeMigrator:
    """Migrating writes ``head`` into the shared fake DB. ``fail`` is a failed migration
    that Postgres rolled back (one transaction: the DB is untouched); with ``partial``
    it is a non-transactional one that left the DB half-done at an unknown revision.
    ``lands_at`` is an image whose own head differs from the release's."""

    db: dict[str, object]
    violations: list[str] = field(default_factory=list)
    fail: bool = False
    partial: bool = False
    lands_at: str | None = None
    unreadable: bool = False

    async def expand_only_violations(self, image: str, from_head: str) -> Sequence[str]:
        return list(self.violations)

    async def upgrade(self, image: str, head: str) -> None:
        if self.fail:
            if self.partial:
                self.db["half_migrated"] = True
                self.db["head"] = "9999_half_done"
            raise RuntimeError("migration failed")
        self.db["head"] = self.lands_at or head

    async def current_head(self) -> str | None:
        if self.unreadable:
            return None
        head = self.db.get("head")
        return str(head) if head is not None else None


@dataclass
class FakeHealthGate:
    failing: set[str] = field(default_factory=set)
    elapsed_s: float = 3.0
    runs: int = 0

    async def run(self, budget: timedelta = timedelta(seconds=120)) -> HealthReport:
        self.runs += 1
        return HealthReport(
            results=tuple(HealthResult(n, n not in self.failing,
                                       "" if n not in self.failing else "fake failure")
                          for n in HEALTH_CHECKS),
            elapsed_s=self.elapsed_s)


@dataclass
class FakeUpdaterStore:
    text: str | None = None
    saves: int = 0

    def load(self) -> UpdaterState | None:
        return None if self.text is None else UpdaterState.loads(self.text)

    def save(self, state: UpdaterState) -> None:
        self.text = state.dumps()  # round trip on every save, like the real file
        self.saves += 1


# ------------------------------------------------------------------ backups


@dataclass
class FakeBackupRepo:
    """restic in memory: snapshots hold path -> bytes; ``forget`` keeps the newest N
    per day/week/month like restic's ``--keep-*`` (simplified: by calendar keys)."""

    files: dict[str, bytes] = field(default_factory=dict)  # the "data dir" being backed up
    snaps: dict[str, tuple[Snapshot, dict[str, bytes]]] = field(default_factory=dict)
    initialised: bool = False
    corrupt: bool = False
    now: datetime = field(default_factory=lambda: datetime(2026, 1, 1, 2, 30, tzinfo=UTC))
    restored_into: dict[str, dict[str, bytes]] = field(default_factory=dict)

    async def init_if_missing(self) -> bool:
        created = not self.initialised
        self.initialised = True
        return created

    async def backup(self, paths: Sequence[str], tags: Sequence[str]) -> Snapshot:
        if not self.initialised:
            raise RuntimeError("repository not initialised")
        sid = secrets.token_hex(4)
        picked = {p: b for p, b in self.files.items()
                  if any(p == root or p.startswith(root.rstrip("/") + "/") for root in paths)}
        snap = Snapshot(id=sid, time=self.now, tags=tuple(tags), paths=tuple(paths))
        self.snaps[sid] = (snap, picked)
        return snap

    async def snapshots(self) -> Sequence[Snapshot]:
        return sorted((s for s, _ in self.snaps.values()), key=lambda s: s.time)

    async def restore(self, snapshot_id: str, into: str) -> None:
        self.restored_into[into] = dict(self.snaps[snapshot_id][1])

    async def forget(self, retention: Retention) -> Sequence[str]:
        snaps = sorted((s for s, _ in self.snaps.values()), key=lambda s: s.time,
                       reverse=True)
        keep: set[str] = set()
        for n, key in ((retention.daily, lambda t: t.date()),
                       (retention.weekly, lambda t: t.isocalendar()[:2]),
                       (retention.monthly, lambda t: (t.year, t.month))):
            seen: list[object] = []
            for s in snaps:
                k = key(s.time)
                if k not in seen and len(seen) < n:
                    seen.append(k)
                    keep.add(s.id)
        gone = [sid for sid in self.snaps if sid not in keep]
        for sid in gone:
            del self.snaps[sid]
        return gone

    async def check(self, subset: str = "5%") -> bool:
        return not self.corrupt


@dataclass
class FakePgDumper:
    db: dict[str, object] = field(default_factory=dict)
    out: dict[str, dict[str, object]] = field(default_factory=dict)

    async def dump(self, out_path: str) -> int:
        self.out[out_path] = dict(self.db)
        return len(repr(self.db))

    async def restore(self, dump_path: str) -> None:
        self.db.clear()
        self.db.update(self.out[dump_path])


# ------------------------------------------------------------------ statistics


@dataclass
class FakeCollector:
    """What reaches the collector behind the relay: bodies and the headers left."""

    received: list[tuple[StatsPayload, dict[str, str]]] = field(default_factory=list)

    def accept(self, body: bytes, headers: Mapping[str, str],
               allow_list: Sequence[str] | None = None) -> StatsPayload:
        p = parse_relay_body(body, allow_list)
        self.received.append((p, dict(headers)))
        return p


__all__ = [
    "FakeBackupRepo", "FakeCollector", "FakeDbSnapshots", "FakeHealthGate", "FakeMigrator",
    "FakePgDumper", "FakeReleaseFeed", "FakeStack", "FakeUpdaterStore", "FakeVerifier",
    "fake_key", "fake_sign", "images_for", "release",
]
