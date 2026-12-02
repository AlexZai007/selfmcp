"""AES-GCM sealing of draft args and previews at rest (M1 stub key; M2 moves to vaultd)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE = 12


class Sealer:
    """Seals JSON with AES-GCM. ``key`` may be a loader, called on first use (so merely
    registering the module never touches the key file)."""

    def __init__(self, key: bytes | Callable[[], bytes]) -> None:
        self._key = key
        self._aead_obj: AESGCM | None = None

    @property
    def _aead(self) -> AESGCM:
        if self._aead_obj is None:
            raw = self._key() if callable(self._key) else self._key
            self._aead_obj = AESGCM(hashlib.sha256(raw).digest())
        return self._aead_obj

    def seal(self, obj: Any, *, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE)
        raw = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        return nonce + self._aead.encrypt(nonce, raw, aad)

    def open(self, blob: bytes, *, aad: bytes) -> Any:
        return json.loads(self._aead.decrypt(blob[:NONCE], blob[NONCE:], aad))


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
