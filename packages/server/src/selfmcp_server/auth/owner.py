"""Owner factors for M1: password (Argon2id) + TOTP (ARCH §5.4). Passkeys arrive in M2."""

from __future__ import annotations

import asyncio
import hmac

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from selfmcp_core.clock import Clock
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.auth.records import OwnerRec
from selfmcp_server.auth.store import AuthStore

TOTP_ISSUER = "SelfMCP"
_TOTP_AAD = b"owner-totp"


class OwnerAuth:
    def __init__(self, store: AuthStore, key: ServerKey, config: AuthConfig, clock: Clock) -> None:
        self.store, self.key, self.clock = store, key, clock
        self.hasher = PasswordHasher(memory_cost=config.argon2_memory_kib,
                                     time_cost=config.argon2_time_cost,
                                     parallelism=config.argon2_parallelism)
        self._dummy: str | None = None

    def hash_password(self, password: str) -> str:
        return self.hasher.hash(password)

    def _check_pw(self, pw_hash: str, password: str) -> bool:
        try:
            return self.hasher.verify(pw_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    async def verify_password(self, owner: OwnerRec | None, password: str) -> bool:
        if owner is None:  # same cost either way
            if self._dummy is None:
                self._dummy = await asyncio.to_thread(self.hasher.hash, "selfmcp-dummy")
            await asyncio.to_thread(self._check_pw, self._dummy, password)
            return False
        return await asyncio.to_thread(self._check_pw, owner.pw_hash, password)

    def totp_secret(self, owner: OwnerRec) -> str | None:
        if owner.totp_secret_enc is None:
            return None
        return self.key.decrypt(owner.totp_secret_enc, _TOTP_AAD).decode()

    def encrypt_totp(self, secret: str) -> bytes:
        return self.key.encrypt(secret.encode(), _TOTP_AAD)

    async def verify_totp(self, owner: OwnerRec, code: str) -> bool:
        """±1 step window; a step accepted once is never accepted again.

        The last accepted step lives in the store (atomic compare-and-set), so the replay
        guard holds across restarts and workers.
        """
        secret = self.totp_secret(owner)
        code = code.strip().replace(" ", "")
        if secret is None or not code.isdigit():
            return False
        totp = pyotp.TOTP(secret)
        now = self.clock.now()
        step = int(now.timestamp()) // totp.interval
        for s in (step - 1, step, step + 1):
            if hmac.compare_digest(totp.generate_otp(s), code):
                return await self.store.claim_totp_step(owner.id, s)
        return False

    async def bootstrap(self, login: str, password: str) -> tuple[OwnerRec, str]:
        """Create the owner; returns it and the ``otpauth://`` provisioning URI (shown once)."""
        if await self.store.get_owner() is not None:
            raise RuntimeError("owner already exists")
        if len(password) < 12:
            raise ValueError("owner password must be at least 12 characters")
        secret = pyotp.random_base32()
        pw_hash = await asyncio.to_thread(self.hash_password, password)
        owner = await self.store.create_owner(login, pw_hash, self.encrypt_totp(secret))
        uri = pyotp.TOTP(secret).provisioning_uri(name=login, issuer_name=TOTP_ISSUER)
        return owner, uri
