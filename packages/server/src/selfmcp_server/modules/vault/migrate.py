"""Move connector secrets of the M2a ``FileSecretStore`` into vaultd (PLAN M3: "secret
store of M2a replaced by vaultd"). Pure over a ``VaultClient``: the caller reads the old
store and rewrites the refs its instances keep; nothing in the old file is deleted here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from selfmcp_core.contracts.vault import VaultClient


@dataclass(frozen=True)
class InstanceSecrets:
    """One connector instance: the slots of its approved manifest and the values the old
    store held for them (a slot without a value is declared and left empty)."""

    inputs: Sequence[str] = ()
    outputs: Sequence[str] = ()
    values: Mapping[str, str] = field(default_factory=dict, repr=False)


async def import_connector_secrets(
        client: VaultClient, instances: Mapping[str, InstanceSecrets]) -> dict[str, dict[str, str]]:
    """Declare every instance's slots and store its values as ``service`` class items that
    vaultd creates itself (fresh-item rule, ADR 0020 #19). Returns ``{instance: {slot: new
    ref}}``. Safe to run again: a slot that already has a value is overwritten in its own
    item with the same value. Works while the vault is locked."""
    refs: dict[str, dict[str, str]] = {}
    for upstream_id, inst in instances.items():
        await client.declare_slots(upstream_id, list(inst.inputs), list(inst.outputs))
        out = refs.setdefault(upstream_id, {})
        for slot, value in inst.values.items():
            if slot in inst.outputs:
                out[slot] = await client.write_output(upstream_id, slot, value)
            else:  # an undeclared slot is refused by vaultd (``secret_not_allowed``)
                out[slot] = await client.set_slot(upstream_id, slot, value)
    return refs
