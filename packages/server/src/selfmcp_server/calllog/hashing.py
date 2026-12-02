"""``args_hash`` = HMAC-SHA256(server log key, canonical JSON of args with ``$secret`` refs).

The hash lets the log correlate identical calls without storing any argument value.
Callers hash the arguments *before* secret injection, so refs, never values, are hashed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KEY_BYTES = 32


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str).encode("utf-8")


class ArgsHasher:
    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("args hash key must be at least 16 bytes")
        self._key = key

    def digest(self, args: Any) -> tuple[bytes, int]:
        """Return (hmac digest, canonical size in bytes)."""
        raw = canonical_json(args)
        return hmac.new(self._key, raw, hashlib.sha256).digest(), len(raw)


def load_or_create_key(path: Path) -> bytes:
    """Read the key file, creating it (mode 0600) when missing."""
    if path.exists():
        data = path.read_bytes().strip()
        return bytes.fromhex(data.decode("ascii"))
    key = secrets.token_bytes(KEY_BYTES)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(key.hex())
    return key


def hasher_from(key_value: str | None, key_file: Path) -> ArgsHasher:
    if key_value:
        return ArgsHasher(hashlib.sha256(key_value.encode("utf-8")).digest())
    try:
        return ArgsHasher(load_or_create_key(key_file))
    except OSError:
        # Read-only data dir (tests, dry runs): hashes stay consistent for this process only.
        log.warning("call log key file not writable; using an ephemeral key")
        return ArgsHasher(secrets.token_bytes(KEY_BYTES))
