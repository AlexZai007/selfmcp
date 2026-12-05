"""Token material, hashing, PKCE, server key, signed consent transactions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TokenKind = Literal["static", "access", "refresh"]
PREFIX: dict[str, str] = {"static": "smcp_st_", "access": "smcp_at_", "refresh": "smcp_rt_"}
_PKCE_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_CHALLENGE = re.compile(r"^[A-Za-z0-9\-_]{43}$")
_DURATION = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def new_token(kind: TokenKind) -> str:
    return PREFIX[kind] + secrets.token_urlsafe(32)


def new_secret(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def token_hash(raw: str) -> bytes:
    """SHA-256 of the opaque token; the only form stored (ARCH §5.2)."""
    return hashlib.sha256(raw.encode("utf-8")).digest()


def secret_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def valid_challenge(challenge: str) -> bool:
    return bool(_PKCE_CHALLENGE.match(challenge))


def pkce_ok(verifier: str, challenge: str) -> bool:
    """RFC 7636 S256 (plain is not supported)."""
    if not _PKCE_VERIFIER.match(verifier):
        return False
    calc = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return hmac.compare_digest(calc, challenge)


def parse_duration(text: str) -> timedelta:
    """``90d``, ``12h``, ``30m``, ``2w``, ``45s``."""
    m = _DURATION.match(text)
    if not m:
        raise ValueError(f"bad duration '{text}' (use e.g. 90d, 12h)")
    return timedelta(seconds=int(m.group(1)) * _UNITS[m.group(2)])


class ServerKey:
    """32-byte key in ``/data/secrets/server.key`` (ARCH §5.4). Created 0600 if missing.

    Derived sub-keys: AES-GCM for TOTP secrets at rest, HMAC for consent transactions.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._key: bytes | None = None

    def _load(self) -> bytes:
        if self._key is None:
            if not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(secrets.token_bytes(32))
            key = self.path.read_bytes()
            if len(key) < 32:
                raise RuntimeError(f"server key {self.path} is shorter than 32 bytes")
            self._key = key[:32]
        return self._key

    def _derive(self, label: bytes) -> bytes:
        return hmac.new(self._load(), label, hashlib.sha256).digest()

    def derive(self, label: bytes) -> bytes:
        """A 32-byte sub-key for one purpose (e.g. ``selfmcp/telegram/v1``, ADR 0102)."""
        return self._derive(label)

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(self._derive(b"selfmcp/aead/v1")).encrypt(nonce, plaintext, aad)

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes:
        return AESGCM(self._derive(b"selfmcp/aead/v1")).decrypt(blob[:12], blob[12:], aad)

    def sign(self, payload: dict[str, Any]) -> str:
        body = b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        mac = hmac.new(self._derive(b"selfmcp/txn/v1"), body.encode(), hashlib.sha256).digest()
        return f"{body}.{b64url(mac)}"

    def unsign(self, blob: str) -> dict[str, Any] | None:
        body, _, mac = blob.partition(".")
        if not body or not mac:
            return None
        want = hmac.new(self._derive(b"selfmcp/txn/v1"), body.encode(), hashlib.sha256).digest()
        try:
            if not hmac.compare_digest(b64url_decode(mac), want):
                return None
            data = json.loads(b64url_decode(body))
        except (ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None
