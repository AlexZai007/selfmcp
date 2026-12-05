"""Where the bot token lives (ADR 0102): a ``service`` item in the vault, bound to the
input slot ``bot_token`` of the pseudo-upstream ``selfmcp.telegram``. Service items are
sealed under the server key, so the bot keeps working while the owner's vault is locked
(like connector secrets, ADR 0002 Q1). Never in a file, a log line or a page."""

from __future__ import annotations

from typing import Any, Protocol

UPSTREAM = "selfmcp.telegram"
SLOT = "bot_token"


class TokenStore(Protocol):
    async def get(self) -> str | None: ...
    async def put(self, token: str) -> None: ...
    async def forget(self) -> None: ...


class VaultTokenStore:
    def __init__(self, client: Any) -> None:
        self.client = client

    async def _declare(self) -> None:
        await self.client.declare_slots(UPSTREAM, [SLOT], [])

    async def get(self) -> str | None:
        try:
            await self._declare()
            got = await self.client.resolve_slots(UPSTREAM, {SLOT: SLOT})
        except Exception:  # not set, unbound, vault down: the bot just does not run
            return None
        value = got.get(SLOT) if isinstance(got, dict) else None
        return value if isinstance(value, str) and value else None

    async def put(self, token: str) -> None:
        await self._declare()
        await self.client.set_slot(UPSTREAM, SLOT, token)

    async def forget(self) -> None:
        # unbinds the slot; the item itself stays in the vault (nothing is erased)
        await self.client.unbind(UPSTREAM)


class MemoryTokenStore:
    """Fakes mode and tests only."""

    def __init__(self) -> None:
        self._token: str | None = None

    async def get(self) -> str | None:
        return self._token

    async def put(self, token: str) -> None:
        self._token = token

    async def forget(self) -> None:
        self._token = None
