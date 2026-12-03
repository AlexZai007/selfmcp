"""Secret resolution (PLAN M1 Interfaces). M1: dev.env stub; M2a: server-key file;
M3: ``selfmcp_core.vault_secrets.VaultSecrets`` over a ``contracts.vault.VaultClient``.

``ref`` is a vault item id (``v_...``, optionally ``v_...#field``) or, for values core
stored itself (setup answers, secret outputs), the slot name. vaultd answers only for refs
bound to ``upstream_id`` and slots the approved manifest declares.
"""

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
