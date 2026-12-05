"""``SecretResolver`` + ``SecretSink`` over a vaultd client: the M3 real implementation
(PLAN M3 Interfaces, ADR 0040). Works with any ``contracts.vault.VaultClient`` — the real
UDS client of ``packages/vaultd`` or ``testing.vault_fakes.FakeVault``.

Policy stays in vaultd: this adapter adds nothing except scrubber registration of values
it hands out or stores, and mapping ``VaultUnavailable`` to ``VaultLocked`` for resolution
(a call that needs a secret while vaultd is down fails the same way as while locked).
"""

from __future__ import annotations

from selfmcp_core.contracts.secrets import SecretNotFound, SecretResolver, VaultLocked
from selfmcp_core.contracts.vault import VaultClient, VaultStatus, VaultUnavailable
from selfmcp_core.scrub import Scrubber, default_scrubber


class VaultSecrets:
    def __init__(self, client: VaultClient, *, scrubber: Scrubber | None = None) -> None:
        self._client = client
        self._scrubber = scrubber if scrubber is not None else default_scrubber
        # Last known lock state, readable without I/O (``tiering.view.vault_state`` reads
        # ``resolver.locked``). Unknown counts as locked until ``refresh`` says otherwise.
        self.locked: bool = True

    @property
    def client(self) -> VaultClient:
        return self._client

    # ---- SecretResolver
    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        return (await self.resolve_many({slot: ref}, upstream_id=upstream_id))[slot]

    async def resolve_many(self, refs: dict[str, str], *, upstream_id: str) -> dict[str, str]:
        """All slots of one instance in one round trip (runner start, ARCH §4.11)."""
        try:
            values = await self._client.resolve_slots(upstream_id, refs)
        except VaultUnavailable as e:
            self.locked = True
            raise VaultLocked("vault is not reachable") from e
        except VaultLocked:
            self.locked = True
            raise
        for slot in refs:
            if slot not in values:
                raise SecretNotFound(slot)
        for v in values.values():
            self._scrubber.add_secret(v)
        return values

    # ---- SecretSink
    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        self._scrubber.add_secret(value)  # before it leaves this process
        return await self._client.write_output(upstream_id, slot, value)

    async def unbind(self, upstream_id: str) -> int:
        return await self._client.unbind(upstream_id)

    # ---- state for ``overview`` / ``vault_locked`` results
    async def refresh(self) -> VaultStatus | None:
        """Ask vaultd and update ``locked``; None when it cannot be reached."""
        try:
            st = await self._client.status()
        except VaultUnavailable:
            self.locked = True
            return None
        self.locked = st.locked
        return st

    async def touch(self) -> None:
        """Per owner tool call, in the app: resets the inactivity timer (ARCH §6.3). Never
        raises. Only the ``app`` role may touch; for any other peer this is a no-op, so a
        background job cannot keep the vault open."""
        if self._client.role != "app":
            return
        try:
            self.locked = (await self._client.touch()).locked
        except VaultUnavailable:
            self.locked = True


class VaultArgResolver:
    """``SecretResolver`` for tool-argument ``$secret`` refs over vaultd (ADR 0093).

    A ref ``<item>/<field>`` (or ``<item>#<field>``) at an argument slot (a JSON pointer)
    is answered by vaultd's ``resolve_bound``: the item must be bound to the calling
    instance, which vaultd checks, so this adapter adds no policy. Refs vaultd does not
    know (``SecretNotFound``) and every non-argument slot go to ``fallback`` (the M1
    ``dev.env`` resolver behind the gateway's binding check). A bound-but-wrong instance
    is refused, never retried elsewhere."""

    def __init__(self, client: VaultClient, fallback: SecretResolver | None, *,
                 scrubber: Scrubber | None = None) -> None:
        self._client = client
        self._fallback = fallback
        self._scrubber = scrubber if scrubber is not None else default_scrubber

    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        item, sep, name = ref.partition("/")
        if not sep:
            item, sep, name = ref.partition("#")
        if slot.startswith("/") and item and name:
            try:
                value = await self._client.resolve_bound(upstream_id, item, name)
            except VaultUnavailable as e:
                raise VaultLocked("vault is not reachable") from e
            except SecretNotFound:
                if self._fallback is None:
                    raise
            else:
                self._scrubber.add_secret(value)
                return value
        if self._fallback is None:
            raise SecretNotFound(slot)
        return await self._fallback.resolve(ref, upstream_id=upstream_id, slot=slot)
