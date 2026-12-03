"""Key hierarchy primitives (ARCH §6.2): Argon2id, HKDF, AES-256-GCM wraps, recovery phrase.

Nothing here knows about storage or policy. Keys live in ``Key`` objects: a ``bytearray``
that libsodium ``mlock``s where it can and zeroes on ``wipe`` (best effort in Python: the
AEAD call still copies the key for the duration of one operation).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import asdict, dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_BYTES = 32
NONCE_BYTES = 12
SALT_BYTES = 16
# Refused below this (OWASP floor for Argon2id) unless the daemon runs with SELFMCP_ENV=test.
MIN_KDF_MEMORY_KIB = 19 * 1024


class CryptoError(Exception):
    """Wrong key, tampered ciphertext or malformed input. Never carries key material."""


@dataclass(frozen=True)
class KdfParams:
    """Argon2id cost. Default is ARCH §6.2: m = 256 MiB, t = 3, p = 1."""

    memory_kib: int = 256 * 1024
    time_cost: int = 3
    parallelism: int = 1
    algo: str = "argon2id"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> KdfParams:
        return cls(int(d["memory_kib"]), int(d["time_cost"]), int(d["parallelism"]),
                   str(d.get("algo", "argon2id")))


def _sodium() -> Any:
    try:
        from nacl import _sodium  # type: ignore[attr-defined]

        return _sodium
    except Exception:  # pragma: no cover - pynacl is a hard dependency
        return None


class Key:
    """32 secret bytes, locked in RAM where the OS allows it, zeroed on ``wipe``."""

    __slots__ = ("_buf", "locked")

    def __init__(self, material: bytes | bytearray) -> None:
        if len(material) != KEY_BYTES:
            raise CryptoError("bad key length")
        self._buf = bytearray(material)
        self.locked = False
        na = _sodium()
        if na is not None:
            try:
                self.locked = na.lib.sodium_mlock(na.ffi.from_buffer(self._buf),
                                                  len(self._buf)) == 0
            except Exception:
                self.locked = False

    @classmethod
    def random(cls) -> Key:
        return cls(os.urandom(KEY_BYTES))

    @property
    def alive(self) -> bool:
        return len(self._buf) == KEY_BYTES

    def raw(self) -> bytes:
        if not self.alive:
            raise CryptoError("key wiped")
        return bytes(self._buf)

    def wipe(self) -> None:
        if not self._buf:
            return
        na = _sodium()
        with contextlib.suppress(Exception):
            if na is not None:
                ptr = na.ffi.from_buffer(self._buf)
                na.lib.sodium_memzero(ptr, len(self._buf))
                if self.locked:
                    na.lib.sodium_munlock(ptr, len(self._buf))
                del ptr
        for i in range(len(self._buf)):
            self._buf[i] = 0
        try:
            self._buf.clear()
        except BufferError:  # a cffi view is still alive; the bytes are zero already
            self._buf = bytearray()
        self.locked = False

    def __repr__(self) -> str:
        return "Key(<hidden>)"


def seal(key: Key | bytes, plaintext: bytes, aad: bytes) -> bytes:
    """AES-256-GCM; returns ``nonce ‖ ciphertext ‖ tag``."""
    raw = key.raw() if isinstance(key, Key) else key
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(raw).encrypt(nonce, plaintext, aad)


def open_(key: Key | bytes, blob: bytes, aad: bytes) -> bytes:
    raw = key.raw() if isinstance(key, Key) else key
    if len(blob) < NONCE_BYTES + 16:
        raise CryptoError("ciphertext too short")
    try:
        return AESGCM(raw).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], aad)
    except InvalidTag as e:
        raise CryptoError("cannot decrypt") from e


def hkdf(material: bytes, info: str, *, salt: bytes | None = None) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt,
                info=info.encode()).derive(material)


def password_kek(password: str, salt: bytes, params: KdfParams) -> bytes:
    """``password ──Argon2id──► KEK``. The caller serializes calls: 256 MiB each."""
    from argon2.low_level import Type, hash_secret_raw

    if params.algo != "argon2id":
        raise CryptoError("unsupported KDF")
    return hash_secret_raw(password.encode("utf-8"), salt, time_cost=params.time_cost,
                           memory_cost=params.memory_kib, parallelism=params.parallelism,
                           hash_len=KEY_BYTES, type=Type.ID)


def prf_kek(prf_output: bytes, salt: bytes) -> bytes:
    """``passkey PRF ──HKDF──► KEK_pk`` (one-tap unlock)."""
    if len(prf_output) < 32:
        raise CryptoError("PRF output too short")
    return hkdf(prf_output, "selfmcp-vault-prf-v1", salt=salt)


# ---- recovery phrase: 24 BIP-39 words = 256 bits of entropy

def new_recovery_phrase() -> str:
    from mnemonic import Mnemonic

    return str(Mnemonic("english").generate(strength=256))


def recovery_key(phrase: str) -> bytes:
    """``recovery phrase ──HKDF──► RK``. Raises ``CryptoError`` for a malformed phrase."""
    from mnemonic import Mnemonic

    words = " ".join(phrase.lower().split())
    m = Mnemonic("english")
    if len(words.split()) != 24 or not m.check(words):
        raise CryptoError("bad recovery phrase")
    return hkdf(bytes(m.to_entropy(words)), "selfmcp-vault-recovery-v1")


def digest_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
