"""Sealing of draft args and previews at rest (ARCH §7.2).

Two key sources, recorded per row in ``outbox.key_id``:
- ``outbox.key`` — AES-GCM under a key file in ``<data_dir>/secrets`` (M1; dev and installs
  without vaultd);
- ``vaultd`` — ``VaultClient.seal("outbox", ...)``: the server-key class of vaultd, so drafts
  can be created and executed while the vault is locked (ADR 0040 #4).
A row is always opened with the source that sealed it, so switching sources never strands
pending drafts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE = 12
FILE_KEY_ID = "outbox.key"
VAULT_KEY_ID = "vaultd"


class SealError(Exception):
    """The blob cannot be opened: unknown key source, wrong key, tampered or moved row."""

    code = "key_unavailable"


class Sealer:
    """Seals JSON with AES-GCM. ``key`` may be a loader, called on first use (so merely
    registering the module never touches the key file)."""

    def __init__(self, key: bytes | Callable[[], bytes]) -> None:
        self._key = key
        self._raw: bytes | None = None
        self._aead_obj: AESGCM | None = None

    def _material(self) -> bytes:
        if self._raw is None:
            self._raw = self._key() if callable(self._key) else self._key
        return self._raw

    @property
    def _aead(self) -> AESGCM:
        if self._aead_obj is None:
            self._aead_obj = AESGCM(hashlib.sha256(self._material()).digest())
        return self._aead_obj

    def seal(self, obj: Any, *, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE)
        return nonce + self._aead.encrypt(nonce, _dump(obj), aad)

    def open(self, blob: bytes, *, aad: bytes) -> Any:
        return json.loads(self._aead.decrypt(blob[:NONCE], blob[NONCE:], aad))

    def mac(self, data: bytes) -> str:
        """Keyed digest for the duplicate check: equal drafts compare equal, and the stored
        value does not confirm a guessed message to someone holding only the database."""
        key = hashlib.sha256(b"selfmcp-outbox-dedupe\0" + self._material()).digest()
        return hmac.new(key, data, hashlib.sha256).hexdigest()[:32]


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


class DraftSealer(Protocol):
    key_id: str

    async def seal(self, obj: Any, *, aad: bytes) -> bytes: ...
    async def open(self, blob: bytes, *, aad: bytes) -> Any: ...


class FileSealer:
    key_id = FILE_KEY_ID

    def __init__(self, sealer: Sealer) -> None:
        self.inner = sealer

    async def seal(self, obj: Any, *, aad: bytes) -> bytes:
        return self.inner.seal(obj, aad=aad)

    async def open(self, blob: bytes, *, aad: bytes) -> Any:
        try:
            return self.inner.open(blob, aad=aad)
        except Exception as exc:  # InvalidTag, bad JSON: never echo the blob
            raise SealError("draft cannot be decrypted") from exc


class _VaultSeal(Protocol):
    async def seal(self, purpose: Any, aad: bytes, data: bytes) -> bytes: ...
    async def unseal(self, purpose: Any, aad: bytes, data: bytes) -> bytes: ...


class VaultSealer:
    """Seals through vaultd (purpose ``outbox``). ``client`` is looked up per call: the
    vault client may be provided after this module registered."""

    key_id = VAULT_KEY_ID

    def __init__(self, client: Callable[[], _VaultSeal | None]) -> None:
        self._client = client

    def _c(self) -> _VaultSeal:
        client = self._client()
        if client is None:
            raise SealError("vaultd is not available")
        return client

    async def seal(self, obj: Any, *, aad: bytes) -> bytes:
        return await self._c().seal("outbox", aad, _dump(obj))

    async def open(self, blob: bytes, *, aad: bytes) -> Any:
        client = self._c()
        try:
            return json.loads(await client.unseal("outbox", aad, blob))
        except Exception as exc:
            raise SealError("draft cannot be decrypted") from exc


class Sealers:
    """The sealer for new drafts plus every source old rows may name."""

    def __init__(self, primary: Callable[[], DraftSealer],
                 known: Mapping[str, DraftSealer]) -> None:
        self._primary = primary
        self._known = dict(known)

    def primary(self) -> DraftSealer:
        return self._primary()

    def for_key(self, key_id: str | None) -> DraftSealer:
        sealer = self._known.get(key_id or FILE_KEY_ID)
        if sealer is None:
            raise SealError(f"unknown key source {key_id!r}")
        return sealer


def load_key(value: str | None, path: Path) -> bytes:
    if value:
        return value.encode("utf-8")
    if path.exists():
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(key.hex())
    return key
