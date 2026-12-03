"""Connector secrets in vaultd (PLAN M3: "secret store of M2a replaced by vaultd").

``VaultdSecretStore`` has the surface of the M2a ``FileSecretStore`` (``SecretSink`` plus
input-slot binding), over a ``contracts.vault.VaultClient``. Every value is a ``service``
class item under the server key, so connectors keep running while the vault is locked
(ADR 0002 Q1); vaultd enforces the fresh-item rule for output slots (ADR 0020 #19) and the
slot declarations, this adapter only keeps them in step with the approved manifest.

``migrate_file_store`` moves what an M2a install kept in ``secrets.bin`` into vaultd once
and renames the file; nothing is deleted.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.secrets import SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import VaultClient
from selfmcp_server.connectors.secrets import FileSecretStore, InstanceScrubber, SlotLookup

log = logging.getLogger(__name__)
MIGRATED_SUFFIX = ".migrated-to-vaultd"


class VaultdSecretStore:
    def __init__(self, client: VaultClient, *, slots: SlotLookup,
                 scrubber: InstanceScrubber) -> None:
        self.client = client
        self._slots = slots
        self._scrub = scrubber
        self._declared: dict[str, tuple[frozenset[str], frozenset[str]]] = {}

    async def _declare(self, upstream_id: str) -> tuple[frozenset[str], frozenset[str]]:
        """Tell vaultd the slots of the approved manifest (idempotent; a slot that is gone
        or changed direction loses its binding there)."""
        inputs, outputs = await self._slots(upstream_id)
        if self._declared.get(upstream_id) != (inputs, outputs):
            await self.client.declare_slots(upstream_id, sorted(inputs), sorted(outputs))
            self._declared[upstream_id] = (inputs, outputs)
        return inputs, outputs

    # ---- SecretSink
    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        _inputs, outputs = await self._declare(upstream_id)
        if slot not in outputs:
            raise SecretNotAllowed(f"{slot} is not an output slot of {upstream_id}")
        if not isinstance(value, str) or not value:
            raise SecretNotAllowed("empty secret output")
        self._scrub.add_permanent(upstream_id, value)  # before anything else sees it
        return await self.client.write_output(upstream_id, slot, value)

    async def unbind(self, upstream_id: str) -> int:
        self._declared.pop(upstream_id, None)
        return await self.client.unbind(upstream_id)

    # ---- input slots (typed by the owner on the setup page)
    async def bind_input(self, upstream_id: str, slot: str, value: str) -> str:
        inputs, outputs = await self._declare(upstream_id)
        if slot in outputs or slot not in inputs:
            raise SecretNotAllowed(f"{slot} is not an input slot of {upstream_id}")
        self._scrub.add_permanent(upstream_id, value)
        return await self.client.set_slot(upstream_id, slot, value)

    async def add_owner_item(self, value: str) -> str:
        """A value the owner pasted on the review screen, before the instance exists: a
        ``service`` item (a connector secret, not a personal one). Returns its id."""
        meta = await self.client.add_item("token", "service", "Pasted connector secret",
                                          {"value": value})
        return meta.id

    async def bind_existing(self, upstream_id: str, slot: str, ref: str) -> None:
        """Bind an existing item to an input slot. Output slots never take one (#19);
        vaultd asks for the owner's proof when the item is a personal one."""
        inputs, outputs = await self._declare(upstream_id)
        if slot in outputs:
            raise SecretNotAllowed("output slots can only hold items core creates")
        if slot not in inputs:
            raise SecretNotAllowed(f"{slot} is not a slot of {upstream_id}")
        await self.client.bind_slot(upstream_id, slot, ref, "value")

    async def bindings(self, upstream_id: str) -> dict[str, str]:
        """Slots of this instance that hold a value (slot -> ref, the slot name)."""
        inputs, outputs = await self._declare(upstream_id)
        out: dict[str, str] = {}
        for slot in sorted(inputs | outputs):
            try:
                await self.client.resolve_slots(upstream_id, {slot: slot})
            except (SecretNotFound, SecretNotAllowed):
                continue
            except VaultLocked:  # bound to a personal item behind the lock: still bound
                pass
            out[slot] = slot
        return out

    async def resolve(self, upstream_id: str, slot: str) -> str:
        """Value of a slot bound to this instance (orchestrator injection only)."""
        await self._declare(upstream_id)
        try:
            values = await self.client.resolve_slots(upstream_id, {slot: slot})
        except SecretNotAllowed as exc:
            raise SecretNotFound(f"{upstream_id}/{slot}") from exc
        if slot not in values:
            raise SecretNotFound(f"{upstream_id}/{slot}")
        return values[slot]


async def migrate_file_store(old: FileSecretStore, new: VaultdSecretStore) -> int:
    """Move every bound slot value of the M2a file store into vaultd, then rename the file
    (``secrets.bin.migrated-to-vaultd``; never deleted). Runs while the vault is locked.
    Values pasted on a review screen that was never approved are not carried over: the
    owner pastes them again. Returns the number of values moved; on any error the file
    stays in place and the next start tries again (the import is idempotent)."""
    from selfmcp_server.modules.vault.migrate import InstanceSecrets, import_connector_secrets

    if not old.path.exists():
        return 0
    state = old._load()
    instances: dict[str, InstanceSecrets] = {}
    for upstream_id, bound in state.bindings.items():
        inputs, outputs = await new._slots(upstream_id)
        values: dict[str, Any] = {}
        for slot, ref in bound.items():
            item = state.items.get(ref)
            if item is not None and slot in inputs | outputs:
                values[slot] = item.value
                new._scrub.add_permanent(upstream_id, item.value)
        instances[upstream_id] = InstanceSecrets(sorted(inputs), sorted(outputs), values)
    refs = await import_connector_secrets(new.client, instances)
    target = Path(str(old.path) + MIGRATED_SUFFIX)
    old.path.replace(target)
    moved = sum(len(v) for v in refs.values())
    log.info("connector secrets moved into vaultd",
             extra={"fields": {"instances": len(instances), "values": moved}})
    return moved


__all__ = ["MIGRATED_SUFFIX", "VaultdSecretStore", "migrate_file_store"]
