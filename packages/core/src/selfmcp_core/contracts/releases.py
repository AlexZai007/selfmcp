"""Signed release metadata ``release.json`` and the rules the updater applies to it
(PLAN M6; ARCH §14.1; ADR 0074).

Pure types and pure validators: no I/O, stdlib only. The signature is a minisign
signature over the **exact bytes** of ``release.json`` (no canonical JSON needed): the
updater verifies the bytes first and parses only bytes that verified. This module parses
the minisign text formats and builds the messages that are signed; the Ed25519 check
itself is a ``SignatureVerifier`` (``selfmcp_updater.minisign`` with libsodium).

The signing key is offline and hardware-backed (owner item B8). Tests sign with a
throwaway key generated at test time (``selfmcp_updater.testing``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any, Literal, Protocol

RELEASE_SCHEMA = "selfmcp.release/v1"
MAX_RELEASE_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 4 * 1024
MAX_CHANGELOG_CHARS = 4000

Channel = Literal["stable", "alpha"]
CHANNELS: tuple[Channel, ...] = ("stable", "alpha")
STABLE_LAG = timedelta(hours=72)  # stable applies a release only >= 72 h after publication
APPLY_WINDOW = (time(3, 0), time(5, 0))  # random time in server-local 03:00-05:00
MAX_VALIDITY = timedelta(days=30)  # expires_at - published_at; the project re-signs
CHECK_EVERY = timedelta(days=1)  # REQ: daily check

# Components every release pins. Others (runners, embedder, egress proxy, deploy bases)
# are optional keys with the same digest rule.
REQUIRED_IMAGES: frozenset[str] = frozenset({"app", "vaultd", "orchestrator", "updater"})
IMAGE_KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
# ``<repo>@sha256:<64 hex>``; the repo part never carries a tag.
IMAGE_REF_RE = re.compile(
    r"^(?P<repo>[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+)"
    r"@sha256:(?P<hex>[0-9a-f]{64})$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?(?:\.dev[0-9]+)?$")
MIGRATION_HEAD_RE = re.compile(r"^[0-9]{4}_[a-z0-9_]{1,80}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_TOP_KEYS = frozenset({
    "schema", "version", "seq", "channel", "published_at", "expires_at", "migration_head",
    "min_from", "images", "digests", "changelog", "next_key"})
_DIGEST_TABLES = ("connectors", "catalog", "catalog_manifests")


class ReleaseError(ValueError):
    """The metadata is malformed. ``str(e)`` is plain text for the panel."""


@dataclass(frozen=True)
class Release:
    """One parsed, signature-checked ``release.json``.

    ``seq`` is monotonic across all channels (a downgrade is ``seq <= installed``).
    ``min_from`` is the oldest *installed seq* that may move to this release directly
    (older installs step through an intermediate release). ``digests`` is the
    ``ReleaseDigests`` JSON (first-party connectors, curated catalog pins) shipped in the
    app image; it is repeated here so the updater can show what trust changes.
    ``next_key`` (a minisign public key) rotates the signing key: it is trusted only
    because this release was signed by the current key, and only after it is applied.
    """

    version: str
    seq: int
    channel: Channel
    published_at: datetime
    expires_at: datetime
    migration_head: str
    min_from: int
    images: Mapping[str, str]
    digests: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    changelog: str = ""
    next_key: str | None = None

    def image(self, component: str) -> str:
        return self.images[component]

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": RELEASE_SCHEMA, "version": self.version, "seq": self.seq,
            "channel": self.channel, "published_at": _iso(self.published_at),
            "expires_at": _iso(self.expires_at), "migration_head": self.migration_head,
            "min_from": self.min_from, "images": dict(sorted(self.images.items())),
            "digests": {k: dict(sorted(v.items())) for k, v in sorted(self.digests.items())},
            "changelog": self.changelog}
        if self.next_key is not None:
            out["next_key"] = self.next_key
        return out

    def to_bytes(self) -> bytes:
        """What the release step writes (and signs). Readers never re-serialise."""
        return (json.dumps(self.to_json(), sort_keys=True, indent=1) + "\n").encode()


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(raw: object, name: str) -> datetime:
    if not isinstance(raw, str) or not raw.endswith("Z"):
        raise ReleaseError(f"{name} must be a UTC timestamp ending in Z")
    try:
        return datetime.fromisoformat(raw[:-1]).replace(tzinfo=UTC)
    except ValueError as e:
        raise ReleaseError(f"{name} is not a timestamp") from e


def _int(raw: object, name: str, minimum: int) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < minimum:
        raise ReleaseError(f"{name} must be an integer >= {minimum}")
    return raw


def parse_release(raw: bytes) -> Release:
    """Strict parser of verified bytes. Unknown keys, tags instead of digests, a missing
    component or a validity longer than ``MAX_VALIDITY`` are refused."""
    if len(raw) > MAX_RELEASE_BYTES:
        raise ReleaseError("release.json is too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ReleaseError("release.json is not JSON") from e
    if not isinstance(data, dict):
        raise ReleaseError("release.json must be an object")
    if unknown := set(data) - _TOP_KEYS:
        raise ReleaseError(f"unknown key {sorted(unknown)[0]!r}")
    if data.get("schema") != RELEASE_SCHEMA:
        raise ReleaseError("not a selfmcp.release/v1 document")
    version = data.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ReleaseError("version must look like 1.2.3")
    channel = data.get("channel")
    if channel not in CHANNELS:
        raise ReleaseError("channel must be stable or alpha")
    published = _ts(data.get("published_at"), "published_at")
    expires = _ts(data.get("expires_at"), "expires_at")
    if not published < expires <= published + MAX_VALIDITY:
        raise ReleaseError("expires_at must be after published_at and within 30 days")
    head = data.get("migration_head")
    if not isinstance(head, str) or not MIGRATION_HEAD_RE.fullmatch(head):
        raise ReleaseError("migration_head must be a revision id like 0010_name")
    seq = _int(data.get("seq"), "seq", 1)
    min_from = _int(data.get("min_from"), "min_from", 0)
    if min_from >= seq:
        raise ReleaseError("min_from must be lower than seq")
    images = data.get("images")
    if not isinstance(images, dict):
        raise ReleaseError("images must be an object")
    for k, v in images.items():
        if not IMAGE_KEY_RE.fullmatch(str(k)) or not isinstance(v, str) \
                or not IMAGE_REF_RE.fullmatch(v):
            raise ReleaseError(f"image {str(k)[:32]!r} must be pinned as repo@sha256:<digest>")
    if missing := REQUIRED_IMAGES - set(images):
        raise ReleaseError(f"image {sorted(missing)[0]!r} is missing")
    digests = data.get("digests", {})
    if not isinstance(digests, dict) or set(digests) - set(_DIGEST_TABLES):
        raise ReleaseError("digests must hold connectors, catalog, catalog_manifests")
    for name, table in digests.items():
        if not isinstance(table, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in table.items()):
            raise ReleaseError(f"digests.{name} must map strings to strings")
    changelog = data.get("changelog", "")
    if not isinstance(changelog, str) or len(changelog) > MAX_CHANGELOG_CHARS:
        raise ReleaseError("changelog must be text of at most 4000 characters")
    next_key = data.get("next_key")
    if next_key is not None:
        if not isinstance(next_key, str):
            raise ReleaseError("next_key must be a minisign public key")
        parse_public_key(next_key)
    return Release(version=version, seq=seq, channel=channel, published_at=published,
                   expires_at=expires, migration_head=head, min_from=min_from,
                   images=dict(images), digests={k: dict(v) for k, v in digests.items()},
                   changelog=changelog, next_key=next_key)


def digest_of(image_ref: str) -> str:
    m = IMAGE_REF_RE.fullmatch(image_ref)
    if not m:
        raise ReleaseError("not a pinned image reference")
    return "sha256:" + m["hex"]


# ------------------------------------------------------------------ minisign formats

SIG_ALG_PREHASHED = b"ED"  # Ed25519 over BLAKE2b-512(file): minisign's default
PK_ALG = b"Ed"
KEY_ID_BYTES = 8
TRUSTED_PREFIX = "trusted comment: "
UNTRUSTED_PREFIX = "untrusted comment: "


@dataclass(frozen=True)
class PublicKey:
    key_id: bytes  # 8 bytes, little-endian in minisign's printed hex
    key: bytes  # 32-byte Ed25519 public key

    @property
    def key_id_hex(self) -> str:
        return self.key_id[::-1].hex().upper()

    def to_text(self, comment: str = "selfmcp release key") -> str:
        b64 = base64.b64encode(PK_ALG + self.key_id + self.key).decode()
        return f"{UNTRUSTED_PREFIX}{comment}\n{b64}\n"


@dataclass(frozen=True)
class Signature:
    key_id: bytes
    signature: bytes  # Ed25519 over BLAKE2b-512 of the file
    trusted_comment: str
    global_signature: bytes  # Ed25519 over signature || trusted_comment


def _b64(line: str, what: str) -> bytes:
    try:
        return base64.b64decode(line.strip(), validate=True)
    except (binascii.Error, ValueError) as e:
        raise ReleaseError(f"{what} is not base64") from e


def parse_public_key(text: str) -> PublicKey:
    """A minisign public key: the file (comment + key line) or the bare key line."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    if lines and lines[0].startswith(UNTRUSTED_PREFIX):
        lines = lines[1:]
    if len(lines) != 1:
        raise ReleaseError("a public key is one base64 line")
    raw = _b64(lines[0], "public key")
    if len(raw) != 2 + KEY_ID_BYTES + 32 or raw[:2] != PK_ALG:
        raise ReleaseError("not a minisign Ed25519 public key")
    return PublicKey(key_id=raw[2:10], key=raw[10:])


def parse_signature(text: str) -> Signature:
    if len(text) > MAX_SIGNATURE_BYTES:
        raise ReleaseError("signature file is too large")
    lines = text.splitlines()
    if len(lines) < 4 or not lines[0].startswith(UNTRUSTED_PREFIX) \
            or not lines[2].startswith(TRUSTED_PREFIX):
        raise ReleaseError("not a minisign signature file")
    raw = _b64(lines[1], "signature")
    if len(raw) != 2 + KEY_ID_BYTES + 64:
        raise ReleaseError("signature has the wrong size")
    if raw[:2] != SIG_ALG_PREHASHED:
        raise ReleaseError("only prehashed (ED) minisign signatures are accepted")
    glob = _b64(lines[3], "global signature")
    if len(glob) != 64:
        raise ReleaseError("global signature has the wrong size")
    return Signature(key_id=raw[2:10], signature=raw[10:],
                     trusted_comment=lines[2][len(TRUSTED_PREFIX):], global_signature=glob)


def signed_digest(payload: bytes) -> bytes:
    """The message of the file signature: BLAKE2b-512 of the file (``ED``)."""
    return hashlib.blake2b(payload, digest_size=64).digest()


def global_message(sig: Signature) -> bytes:
    return sig.signature + sig.trusted_comment.encode("utf-8")


def signature_text(key_id: bytes, signature: bytes, trusted_comment: str,
                   global_signature: bytes) -> str:
    line = base64.b64encode(SIG_ALG_PREHASHED + key_id + signature).decode()
    glob = base64.b64encode(global_signature).decode()
    return (f"{UNTRUSTED_PREFIX}signature from selfmcp release key\n{line}\n"
            f"{TRUSTED_PREFIX}{trusted_comment}\n{glob}\n")


class SignatureVerifier(Protocol):
    def verify(self, payload: bytes, signature: str, key: PublicKey) -> Signature:
        """Return the parsed signature when both the file signature and the global
        signature check out under ``key``; raise ``BadSignature`` otherwise (also when
        the key ids differ)."""


class BadSignature(ReleaseError):
    pass


@dataclass(frozen=True)
class KeyRing:
    """The keys the updater trusts. Alpha has exactly one current key; ``rotate`` takes a
    release that verified under ``current`` and was applied."""

    current: PublicKey

    def rotate(self, applied: Release) -> KeyRing:
        if applied.next_key is None:
            return self
        return KeyRing(current=parse_public_key(applied.next_key))


# ------------------------------------------------------------------ what the updater does

RejectReason = Literal[
    "bad_signature",  # signature or key id does not check out
    "malformed",  # parse_release refused it
    "downgrade",  # seq <= installed seq
    "expired",  # now >= expires_at: freeze attack or a stale mirror
    "too_old",  # installed seq < min_from
    "marked_bad",  # this seq failed its health gate here before
    "wrong_channel",  # an alpha release offered to a stable install
]
WaitReason = Literal["lag", "window", "held"]


@dataclass(frozen=True)
class InstalledRelease:
    version: str
    seq: int
    migration_head: str
    images: Mapping[str, str]
    channel: Channel = "stable"


@dataclass(frozen=True)
class Apply:
    release: Release
    kind: Literal["apply"] = "apply"


@dataclass(frozen=True)
class Wait:
    release: Release
    reason: WaitReason
    until: datetime | None  # None for "held" (until the owner releases the hold)
    kind: Literal["wait"] = "wait"


@dataclass(frozen=True)
class Reject:
    reason: RejectReason
    message: str
    kind: Literal["reject"] = "reject"


Verdict = Apply | Wait | Reject


def decide(release: Release, installed: InstalledRelease, now: datetime, *,
           held: bool = False, bad_seqs: frozenset[int] = frozenset(),
           apply_at: datetime | None = None) -> Verdict:
    """The order matters: refusals first (they are logged and shown), then waits.

    ``apply_at`` is the planned time picked once by ``pick_apply_at`` for this release and
    kept by the updater; a manual "update now" passes ``apply_at=now`` (the 72 h lag still
    holds on stable, the hold does not apply to a manual request: callers pass
    ``held=False``).
    """
    if release.seq <= installed.seq:
        return Reject("downgrade", f"release {release.seq} is not newer than "
                      f"installed {installed.seq}")
    if now >= release.expires_at:
        return Reject("expired", "release metadata has expired; updates are frozen until "
                      "fresh metadata is published")
    if installed.seq < release.min_from:
        return Reject("too_old", f"installed release {installed.seq} must first update "
                      f"to {release.min_from} or later")
    if release.seq in bad_seqs:
        return Reject("marked_bad", "this release failed its health check here")
    if installed.channel == "stable" and release.channel != "stable":
        return Reject("wrong_channel", "alpha releases need the alpha channel")
    if held:
        return Wait(release, "held", None)
    if release.channel == "stable" and installed.channel == "stable":
        ready = release.published_at + STABLE_LAG
        if now < ready:
            return Wait(release, "lag", ready)
    if apply_at is not None and now < apply_at:
        return Wait(release, "window", apply_at)
    return Apply(release)


def pick_apply_at(not_before: datetime, utc_offset: timedelta,
                  rng: random.Random) -> datetime:
    """A random moment in the next server-local 03:00-05:00 window at or after
    ``not_before``. The updater picks it once per release and stores it."""
    local = not_before.astimezone(UTC) + utc_offset
    start_t, end_t = APPLY_WINDOW
    span = int((datetime.combine(local.date(), end_t) -
                datetime.combine(local.date(), start_t)).total_seconds())
    for day in range(3):
        d = local.date() + timedelta(days=day)
        start = datetime.combine(d, start_t, tzinfo=UTC) - utc_offset
        end = start + timedelta(seconds=span)
        if end <= not_before:
            continue
        lo = max(start, not_before)
        return lo + timedelta(seconds=rng.randrange(max(1, int((end - lo).total_seconds()))))
    raise AssertionError("unreachable: a window starts every day")


def check_signed(payload: bytes, signature: str, keys: KeyRing,
                 verifier: SignatureVerifier) -> Release:
    """Verify, then parse: the one way the updater and the restore path read metadata."""
    verifier.verify(payload, signature, keys.current)
    return parse_release(payload)
