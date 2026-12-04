"""The encrypted export file: key slots and AES-256-GCM frames over a gzip'd tar stream
(format: ``selfmcp_core.contracts.bundle``; ARCH §14.3; ADR 0074 #5, ADR 0075).

``ArchiveWriter`` and ``ArchiveReader`` are file-like objects that ``tarfile`` streams
through (``w|gz`` / ``r|gz``), so an archive of any size needs one 1 MiB chunk of memory.
The reader refuses a reordered, dropped, altered or cut-off frame before ``tarfile`` sees
the bytes of that frame.
"""

from __future__ import annotations

import os
import struct
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import IO, Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from selfmcp_core.contracts.bundle import (
    CHUNK,
    KEY_BYTES,
    MAGIC,
    MAX_HEADER,
    NONCE_PREFIX_BYTES,
    PASSWORD_KDF,
    TAG_BYTES,
    BundleError,
    BundleHeader,
    KeySlot,
    frame_aad,
    frame_nonce,
    parse_header,
    recovery_kek,
)

SLOT_NONCE = 12
SALT_BYTES = 16
# Upper bounds for a password slot read from a header (an archive must not make import
# allocate many GiB or spin for minutes).
MAX_KDF_MEMORY_KIB = 1024 * 1024
MAX_KDF_TIME = 10
MAX_KDF_PARALLELISM = 8


class WrongKey(BundleError):
    """Neither the recovery phrase nor the password opened the archive."""


def phrase_entropy(phrase: str) -> bytes:
    """BIP-39 entropy of the 24-word recovery phrase (checksum verified)."""
    from mnemonic import Mnemonic

    words = " ".join(phrase.lower().split())
    m = Mnemonic("english")
    if len(words.split()) != 24 or not m.check(words):
        raise WrongKey("that is not a valid 24-word recovery phrase")
    return bytes(m.to_entropy(words))


def password_kek(password: str, salt: bytes, kdf: Mapping[str, Any]) -> bytes:
    from argon2.low_level import Type, hash_secret_raw

    if kdf.get("name") != "argon2id":
        raise BundleError("unknown password KDF")
    t, m, p = int(kdf["time_cost"]), int(kdf["memory_kib"]), int(kdf["parallelism"])
    if not (1 <= t <= MAX_KDF_TIME and 8 * p <= m <= MAX_KDF_MEMORY_KIB
            and 1 <= p <= MAX_KDF_PARALLELISM):
        raise BundleError("password KDF parameters out of range")
    return hash_secret_raw(password.encode("utf-8"), salt, time_cost=t, memory_cost=m,
                           parallelism=p, hash_len=KEY_BYTES, type=Type.ID)


def _wrap(kek: bytes, data_key: bytes, slot_aad: bytes) -> bytes:
    nonce = os.urandom(SLOT_NONCE)
    return nonce + AESGCM(kek).encrypt(nonce, data_key, slot_aad)


def _unwrap(kek: bytes, slot: KeySlot) -> bytes | None:
    w = slot.wrapped_key
    try:
        return AESGCM(kek).decrypt(w[:SLOT_NONCE], w[SLOT_NONCE:], slot.aad())
    except InvalidTag:
        return None


def make_slots(data_key: bytes, *, phrase: str, password: str | None = None,
               password_kdf: Mapping[str, Any] = PASSWORD_KDF) -> tuple[KeySlot, ...]:
    """The recovery slot always; a password slot when a password is given."""
    salt = os.urandom(SALT_BYTES)
    probe = KeySlot("recovery", salt, b"", {"name": "hkdf-sha256"})
    slots = [KeySlot("recovery", salt, _wrap(recovery_kek(phrase_entropy(phrase), salt),
                                             data_key, probe.aad()), dict(probe.kdf))]
    if password:
        psalt = os.urandom(SALT_BYTES)
        kdf = dict(password_kdf)
        pprobe = KeySlot("password", psalt, b"", kdf)
        slots.append(KeySlot("password", psalt, _wrap(password_kek(password, psalt, kdf),
                                                      data_key, pprobe.aad()), kdf))
    return tuple(slots)


def open_slots(header: BundleHeader, *, phrase: str | None = None,
               password: str | None = None) -> bytes:
    """The data key from whichever secret was given. ``WrongKey`` when none opens it."""
    for slot in header.slots:
        if slot.kind == "recovery" and phrase:
            key = _unwrap(recovery_kek(phrase_entropy(phrase), slot.salt), slot)
        elif slot.kind == "password" and password:
            key = _unwrap(password_kek(password, slot.salt, slot.kdf), slot)
        else:
            continue
        if key is not None and len(key) == KEY_BYTES:
            return key
    if password and not any(s.kind == "password" for s in header.slots):
        raise WrongKey("this archive opens only with the recovery phrase")
    raise WrongKey("the recovery phrase or password does not open this archive")


def new_header(*, app_version: str, migration_head: str,
               source_mode: Literal["cloud", "local"],
               slots: tuple[KeySlot, ...], now: datetime | None = None) -> BundleHeader:
    return BundleHeader(created_at=(now or datetime.now(UTC)).replace(microsecond=0),
                        app_version=app_version, migration_head=migration_head,
                        source_mode=source_mode, nonce_prefix=os.urandom(NONCE_PREFIX_BYTES),
                        slots=slots)


class ArchiveWriter:
    """Write-only stream: ``MAGIC | u32 len | header | frames``. Call ``close()`` once:
    it writes the last frame (possibly empty), which carries the "last" flag."""

    def __init__(self, out: IO[bytes], header: BundleHeader, data_key: bytes) -> None:
        raw = header.to_bytes()
        if len(raw) > MAX_HEADER:
            raise BundleError("archive header too large")
        self._out, self._aead = out, AESGCM(data_key)
        self._digest, self._prefix = header.digest(), header.nonce_prefix
        self._buf = bytearray()
        self._index = 0
        self._closed = False
        out.write(MAGIC + struct.pack(">I", len(raw)) + raw)

    def _emit(self, chunk: bytes, last: bool) -> None:
        ct = self._aead.encrypt(frame_nonce(self._prefix, self._index), chunk,
                                frame_aad(self._digest, self._index, last))
        self._out.write(struct.pack(">I", len(ct)) + ct)
        self._index += 1

    def write(self, data: bytes) -> int:
        if self._closed:
            raise ValueError("archive closed")
        self._buf += data
        while len(self._buf) > CHUNK:  # strictly more: the final frame is never skipped
            self._emit(bytes(self._buf[:CHUNK]), last=False)
            del self._buf[:CHUNK]
        return len(data)

    def flush(self) -> None:
        self._out.flush()

    def close(self) -> None:
        if not self._closed:
            self._emit(bytes(self._buf), last=True)
            self._buf.clear()
            self._closed = True
            self._out.flush()


def read_header(src: IO[bytes]) -> BundleHeader:
    head = src.read(len(MAGIC) + 4)
    if len(head) < len(MAGIC) + 4 or head[:len(MAGIC)] != MAGIC:
        if head[:len(MAGIC) - 1] == MAGIC[:-1]:
            raise BundleError("this archive was written by a newer SelfMCP")
        raise BundleError("not a SelfMCP export file")
    (n,) = struct.unpack(">I", head[len(MAGIC):])
    if not 0 < n <= MAX_HEADER:
        raise BundleError("bad archive header length")
    raw = src.read(n)
    if len(raw) != n:
        raise BundleError("the archive is cut off")
    return parse_header(raw)


class ArchiveReader:
    """Read-only stream of the plaintext. A frame is decrypted with ``last=True`` only when
    nothing follows it, so dropping the tail or any frame fails authentication."""

    def __init__(self, src: IO[bytes], header: BundleHeader, data_key: bytes) -> None:
        self._src, self._aead = src, AESGCM(data_key)
        self._digest, self._prefix = header.digest(), header.nonce_prefix
        self._index = 0
        self._buf = b""
        self._pending = self._next_ct()
        self._done = False

    def _next_ct(self) -> bytes | None:
        n = self._src.read(4)
        if not n:
            return None
        if len(n) != 4:
            raise BundleError("the archive is cut off")
        (size,) = struct.unpack(">I", n)
        if not TAG_BYTES <= size <= CHUNK + TAG_BYTES:
            raise BundleError("the archive is damaged (bad frame size)")
        ct = self._src.read(size)
        if len(ct) != size:
            raise BundleError("the archive is cut off")
        return ct

    def _fill(self) -> None:
        if self._done:
            return
        ct = self._pending
        if ct is None:
            raise BundleError("the archive is cut off")
        nxt = self._next_ct()
        last = nxt is None
        try:
            pt = self._aead.decrypt(frame_nonce(self._prefix, self._index), ct,
                                    frame_aad(self._digest, self._index, last))
        except InvalidTag as e:
            raise BundleError("the archive was changed, reordered or cut off") from e
        self._index += 1
        self._pending, self._done = nxt, last
        self._buf += pt

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            while not self._done:
                self._fill()
            out, self._buf = self._buf, b""
            return out
        while len(self._buf) < n and not self._done:
            self._fill()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def drain(self) -> None:
        """Authenticate every remaining frame (the tar reader may stop before the end)."""
        while not self._done:
            self._fill()
            self._buf = b""
