"""Secret resolution (PLAN M1 Interfaces). M1: dev.env stub; M2: vaultd client."""

from __future__ import annotations

from typing import Protocol


class SecretError(Exception):
    code = "secret_error"


class VaultLocked(SecretError):
    code = "vault_locked"


class SecretNotAllowed(SecretError):
    """Ref not bound to this upstream/slot, or ``$secret`` outside a declared slot."""

    code = "secret_not_allowed"


class SecretNotFound(SecretError):
    code = "secret_not_found"


class SecretResolver(Protocol):
    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str: ...
