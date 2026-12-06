"""Export / import archive (mode moves): file format, inner layout, which tables move
(PLAN M6; ARCH §14.3; ADR 0074).

``selfmcp export --out <file>`` writes one encrypted file; ``selfmcp import <file>`` on a
fresh install of any mode reads it and then runs the restore steps of
``contracts.backups.RESTORE_ORDER`` (same code path as a restic restore, other transport).

File layout (all integers big-endian)::

    MAGIC (16 bytes) | u32 header_len | header JSON (UTF-8) | frame*
    frame = u32 ct_len | AES-256-GCM(data_key, nonce(i), chunk_i, aad(i, last))

The header holds nothing secret: a random 32-byte data key is wrapped once per *slot*
(recovery phrase, vault password), so either unlocks it, and the archive alone reveals
nothing. Every frame's AAD binds the header hash, its index and a "last" flag, so frames
cannot be reordered, dropped or cut off at the end. The plaintext is a ``tar`` stream
compressed with gzip, ``manifest.json`` first.

Devices are exported; tokens, sessions, OAuth clients and client connections are not:
every AI client signs in again on the new server (ADR 0074 #5).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

MAGIC = b"SELFMCP-EXPORT\x00\x01"  # 16 bytes; last byte = format major
HEADER_SCHEMA = "selfmcp.export/v1"
MANIFEST_SCHEMA = "selfmcp.export-manifest/v1"
MAX_HEADER = 16 * 1024
CHUNK = 1024 * 1024  # plaintext bytes per frame (the last may be shorter, even empty)
TAG_BYTES = 16
KEY_BYTES = 32
NONCE_PREFIX_BYTES = 8  # + u32 frame index = 12-byte GCM nonce
MAX_FRAMES = 2**32 - 1
CIPHER = "aes-256-gcm/1MiB-frames"
SLOT_AAD = b"selfmcp-export-slot-v1:"
RECOVERY_KDF_INFO = b"selfmcp-export-recovery-v1"
# Password slot: Argon2id with the vault's defaults (ARCH §6.2); run by the implementation.
PASSWORD_KDF = {"name": "argon2id", "time_cost": 3, "memory_kib": 262144, "parallelism": 1}

SlotKind = Literal["recovery", "password"]


class BundleError(ValueError):
    """Malformed or tampered archive. ``str(e)`` is plain text for the owner."""


@dataclass(frozen=True)
class KeySlot:
    kind: SlotKind
    salt: bytes  # 16..64 bytes
    wrapped_key: bytes  # 12-byte nonce || AES-GCM(kek, data_key, SLOT_AAD + kind)
    kdf: Mapping[str, Any] = field(default_factory=dict)

    def aad(self) -> bytes:
        return SLOT_AAD + self.kind.encode()


@dataclass(frozen=True)
class BundleHeader:
    created_at: datetime
    app_version: str
    migration_head: str
    source_mode: Literal["cloud", "local"]
    nonce_prefix: bytes
    slots: tuple[KeySlot, ...]
    cipher: str = CIPHER

    def to_bytes(self) -> bytes:
        def b64(b: bytes) -> str:
            return base64.b64encode(b).decode()
        doc = {
            "schema": HEADER_SCHEMA, "cipher": self.cipher,
            "created_at": self.created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "app_version": self.app_version, "migration_head": self.migration_head,
            "source_mode": self.source_mode, "nonce_prefix": b64(self.nonce_prefix),
            "slots": [{"kind": s.kind, "salt": b64(s.salt), "wrapped_key": b64(s.wrapped_key),
                       "kdf": dict(s.kdf)} for s in self.slots]}
        return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()

    def digest(self) -> bytes:
        return hashlib.sha256(self.to_bytes()).digest()


def _unb64(v: object, what: str) -> bytes:
    if not isinstance(v, str):
        raise BundleError(f"{what} must be base64 text")
    try:
        return base64.b64decode(v, validate=True)
    except ValueError as e:
        raise BundleError(f"{what} is not base64") from e


def parse_header(raw: bytes) -> BundleHeader:
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise BundleError("archive header is not JSON") from e
    if not isinstance(d, dict) or d.get("schema") != HEADER_SCHEMA:
        raise BundleError("not a SelfMCP export (or a newer format)")
    if d.get("cipher") != CIPHER:
        raise BundleError("unknown cipher")
    if d.get("source_mode") not in ("cloud", "local"):
        raise BundleError("bad source_mode")
    prefix = _unb64(d.get("nonce_prefix"), "nonce_prefix")
    if len(prefix) != NONCE_PREFIX_BYTES:
        raise BundleError("bad nonce_prefix")
    slots: list[KeySlot] = []
    for s in d.get("slots") or ():
        if not isinstance(s, dict) or s.get("kind") not in ("recovery", "password"):
            raise BundleError("bad key slot")
        salt = _unb64(s.get("salt"), "salt")
        wrapped = _unb64(s.get("wrapped_key"), "wrapped_key")
        if not 16 <= len(salt) <= 64 or len(wrapped) != 12 + KEY_BYTES + TAG_BYTES:
            raise BundleError("bad key slot")
        slots.append(KeySlot(kind=s["kind"], salt=salt, wrapped_key=wrapped,
                             kdf=dict(s.get("kdf") or {})))
    if not any(s.kind == "recovery" for s in slots):
        raise BundleError("the archive has no recovery-phrase slot")
    if len({s.kind for s in slots}) != len(slots):
        raise BundleError("duplicate key slot")
    head, ver, created = d.get("migration_head"), d.get("app_version"), d.get("created_at")
    if not all(isinstance(x, str) for x in (head, ver, created)):
        raise BundleError("bad header fields")
    assert isinstance(head, str) and isinstance(ver, str) and isinstance(created, str)
    if not re.fullmatch(r"[0-9]{4}_[a-z0-9_]{1,80}", head):
        raise BundleError("bad migration_head")
    try:
        when = datetime.fromisoformat(created.removesuffix("Z")).replace(tzinfo=UTC)
    except ValueError as e:
        raise BundleError("bad created_at") from e
    out = BundleHeader(created_at=when, app_version=ver, migration_head=head,
                       source_mode=d["source_mode"], nonce_prefix=prefix, slots=tuple(slots))
    if out.to_bytes() != raw:
        raise BundleError("archive header is not in canonical form")
    return out


def frame_nonce(prefix: bytes, index: int) -> bytes:
    if not 0 <= index <= MAX_FRAMES:
        raise BundleError("too many frames")
    return prefix + struct.pack(">I", index)


def frame_aad(header_digest: bytes, index: int, last: bool) -> bytes:
    return header_digest + struct.pack(">IB", index, 1 if last else 0)


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = KEY_BYTES) -> bytes:
    """RFC 5869 (stdlib), so the derivation is pinned by a test vector here."""
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out += block
        i += 1
    return out[:length]


def recovery_kek(phrase_entropy: bytes, salt: bytes) -> bytes:
    """KEK of the recovery slot from the BIP-39 entropy (32 bytes) of the 24-word phrase.
    The phrase has 256 bits of entropy, so no slow KDF is needed (same as vault RK)."""
    if len(phrase_entropy) != 32:
        raise BundleError("the recovery phrase must be 24 words")
    return hkdf_sha256(phrase_entropy, salt, RECOVERY_KDF_INFO)


# ------------------------------------------------------------------ inner layout

Section = Literal[
    "db",  # db/data.dump = pg_dump -Fc --data-only of the EXPORT tables
    "notes",  # notes.bundle = `git bundle create --all` (history included)
    "files",  # files/ marked saved only
    "skills", "profile",
    "vault",  # vault/ blobs; vault rows travel in db (ciphertext + metadata)
    "server_key",  # secrets/server.key.wrapped (under VK)
    "app_keys",  # secrets/keys/: the app's own data keys, only from a server without a
    # vault (no VK to wrap them; ADR 0075 #3, ADR 0080 #1); with a vault they travel
    # only inside server_key
    "connector_sources", "connector_volumes",
    "outbox_sent",  # outbox/sent ledger
    "settings",  # settings.json: non-secret choices outside the db section (the owner's
    # statistics answer from the setup state, ADR 0080 #7)
]
SECTION_PATHS: Mapping[Section, str] = {
    "db": "db/data.dump", "notes": "notes.bundle", "files": "files/", "skills": "skills/",
    "profile": "profile/", "vault": "vault/", "server_key": "secrets/server.key.wrapped",
    "app_keys": "secrets/keys/",
    "connector_sources": "connectors/sources/", "connector_volumes": "connectors/volumes/",
    "outbox_sent": "outbox/sent/", "settings": "settings.json"}
REQUIRED_SECTIONS: frozenset[Section] = frozenset({"db", "notes", "server_key"})
MAX_MEMBER_BYTES = 2 * 1024**3
MAX_MEMBERS = 200_000
_MEMBER_RE = re.compile(r"^[^\x00-\x1f\x7f/\\:*?\"<>|]{1,255}$")


def safe_member_name(name: str) -> str:
    """Archive member names are relative POSIX paths of plain segments: no absolute
    path, no ``..``, no backslash, no empty or dot segment, no control characters."""
    if not name or name.startswith("/") or "\\" in name or len(name) > 1024:
        raise BundleError(f"unsafe member name {name[:80]!r}")
    parts = name.rstrip("/").split("/")
    for p in parts:
        if p in ("", ".", "..") or not _MEMBER_RE.fullmatch(p):
            raise BundleError(f"unsafe member name {name[:80]!r}")
    return name


def section_holds(section: Section, path: str) -> bool:
    """A file entry stays inside its section: a folder section's files sit under its
    folder, a one-file section is exactly its file (ADR 0080 #2). Without this an archive
    sealed by someone else could list ``secrets/local-token`` or ``setup/state.json`` as a
    saved file and the import would write it into the data dir."""
    prefix = SECTION_PATHS[section]
    if prefix.endswith("/"):
        return path.startswith(prefix) and len(path) > len(prefix)
    return path == prefix


MemberType = Literal["file", "dir"]


def check_member(name: str, member_type: str, size: int) -> MemberType:
    """Only regular files and directories are accepted (no links, devices, FIFOs);
    the reader also extracts with ``tarfile`` filter ``data``."""
    safe_member_name(name)
    if member_type not in ("file", "dir"):
        raise BundleError(f"{name[:80]!r}: only files and folders may be in an archive")
    if size < 0 or size > MAX_MEMBER_BYTES:
        raise BundleError(f"{name[:80]!r}: too large")
    return member_type  # type: ignore[return-value]


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int
    section: Section


@dataclass(frozen=True)
class ExportManifest:
    app_version: str
    migration_head: str
    created_at: datetime
    tables: tuple[str, ...]  # exactly the EXPORT tables of the policy at that head
    entries: tuple[ManifestEntry, ...]
    device_count: int = 0

    def sections(self) -> frozenset[str]:
        return frozenset(e.section for e in self.entries)

    def to_json(self) -> dict[str, Any]:
        return {"schema": MANIFEST_SCHEMA, "app_version": self.app_version,
                "migration_head": self.migration_head,
                "created_at": self.created_at.isoformat(), "tables": list(self.tables),
                "device_count": self.device_count,
                "entries": [{"path": e.path, "sha256": e.sha256, "size": e.size,
                             "section": e.section} for e in self.entries]}

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> ExportManifest:
        if d.get("schema") != MANIFEST_SCHEMA:
            raise BundleError("not an export manifest")
        entries = []
        for e in d.get("entries", ()):
            if e.get("section") not in SECTION_PATHS or not re.fullmatch(
                    r"[0-9a-f]{64}", str(e.get("sha256"))):
                raise BundleError("bad manifest entry")
            path = safe_member_name(str(e.get("path")))
            if not section_holds(e["section"], path):
                raise BundleError(f"{path[:80]!r} is outside its section {e['section']}")
            entries.append(ManifestEntry(path=path, sha256=e["sha256"], size=int(e["size"]),
                                         section=e["section"]))
        if len(entries) > MAX_MEMBERS:
            raise BundleError("too many entries")
        m = cls(app_version=str(d["app_version"]), migration_head=str(d["migration_head"]),
                created_at=datetime.fromisoformat(d["created_at"]),
                tables=tuple(d.get("tables", ())), entries=tuple(entries),
                device_count=int(d.get("device_count", 0)))
        if missing := REQUIRED_SECTIONS - m.sections():
            raise BundleError(f"the archive lacks {sorted(missing)[0]}")
        if leak := set(m.tables) & NEVER_EXPORTED:
            raise BundleError(f"the archive carries {sorted(leak)[0]}, which never moves")
        return m


# ------------------------------------------------------------------ which tables move

TablePolicy = Literal[
    "export",  # data moves in db/data.dump
    "rebuild",  # derived: rebuilt on the new server (index, caches, snapshots)
    "transient",  # short-lived work: not moved by design
    "never",  # credentials and sessions: must not leave the server
]
TABLE_POLICY: Mapping[str, TablePolicy] = {
    # identity, devices, connectors and their config
    "owner": "export", "passkey": "export",  # passkeys need the new host's rp id: the
    # hostname flow asks to add one again; old ones stay listed, unusable, until removed
    "device": "export", "device_fact": "export",
    "connector": "export", "connector_source": "export", "connector_update": "export",
    "upstream": "export", "notification_rule": "export", "connector_audit": "export",
    "tool_catalog": "export", "catalog_state": "export", "catalog_annotation": "export",
    "oci_registry_allow": "export", "scaffold_project": "export",
    "settings": "export", "file": "export",  # rows of files marked saved only
    "outbox": "export",  # drafts + send state (with the outbox/sent ledger)
    # vault ciphertext + metadata (vaultd's tables)
    "vault_meta": "export", "vault_item": "export", "vault_blob": "export",
    "vault_slot": "export",
    # logs
    "tool_call": "export", "auth_event": "export",
    # update / backup / statistics history (migration 0010)
    "update_run": "export", "backup_run": "export", "stats_report": "export",
    # spaces and guest links (migration 0011, ADR 0088 G29): links hold token hashes
    # only, so they keep working on the same hostname
    "space": "export", "space_item": "export", "share_link": "export", "guest": "export",
    "space_message": "export", "note_provenance": "export",
    # derived
    "note_chunk": "rebuild", "registry_snapshot": "rebuild", "registry_entry": "rebuild",
    # transient
    "job": "transient", "inbox_item": "transient", "connector_event": "transient",
    "scaffold_test_run": "transient",
    # never: every client signs in again on the new server
    "token": "never", "auth_code": "never", "client_connection": "never",
    "oauth_client": "never", "panel_session": "never", "approval": "never",
    "upstream_oauth_state": "never", "push_subscription": "never",
    "connection_network": "never",
    "guest_login": "never", "guest_token": "never",  # guests sign in again too
}
EXPORT_TABLES: tuple[str, ...] = tuple(sorted(
    t for t, p in TABLE_POLICY.items() if p == "export"))
NEVER_EXPORTED: frozenset[str] = frozenset(
    t for t, p in TABLE_POLICY.items() if p == "never")
# Not application tables: Alembic's head row, procrastinate's queue, call-log partitions
# (they travel inside their parent ``tool_call``).
IGNORED_TABLE_RE = re.compile(
    r"^(alembic_version|procrastinate_.*|tool_call_(default|y[0-9]{4}m[0-9]{2}))$")


def unclassified(tables: Sequence[str]) -> list[str]:
    """Tables a new migration added without a policy: the export refuses to run."""
    return sorted(t for t in tables if t not in TABLE_POLICY
                  and not IGNORED_TABLE_RE.fullmatch(t))


# Settings rows that are per-server and never move (the new server keeps its own).
# ``notes.index_marker`` belongs to ``note_chunk``, which is rebuilt on the new server:
# moving the marker without the index would stop it from indexing the notes.
# The statistics install id is per server too (ADR 0105): a moved server starts a new one.
SETTINGS_NOT_EXPORTED: frozenset[str] = frozenset({"maintenance", "public_url",
                                                   "notes.index_marker",
                                                   "telemetry.install_id",
                                                   "telemetry.last_heartbeat"})

ImportRefusal = Literal[
    "not_fresh",  # the target already has an owner or notes
    "newer_head",  # the archive's migration head is newer than the target release
    "bad_key",  # neither slot opened
    "tampered",  # a frame or a manifest hash did not check out
]


def can_import(archive_head: str, target_head: str) -> bool:
    """Expand-only: data dumped at head X loads into a schema at head >= X."""
    return archive_head[:4] <= target_head[:4]
