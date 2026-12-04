"""The cleanup gates (ARCH §13.7, O18/O23): Trash is enabled only when **all** hold.

1. **hash**: the server manifest matches the local files (phase 9 ``manifest_ok`` and every
   item ``intact``: server copy == what was sent, local file unchanged since);
2. **backup**: a verified off-box restic snapshot exists (phase 9 ``restic_verified`` and a
   backup target that is not "none"); a group of duplicated MCP config entries does not
   need it (the entry lives on in the connector draft and the vault);
3. **clients**: ``self`` answered a real call through every client the installer rewrote.

Otherwise the group is disabled and the only button reads "Keep (recommended until backups
are set up)". ``CleanupGroup`` in the state refuses ``trash`` while ``enabled`` is false.
"""

from __future__ import annotations

from dataclasses import dataclass

from selfmcp_installer.clients.rewrite import applies
from selfmcp_installer.contracts.state import CleanupGroup, InstallState
from selfmcp_installer.trash.groups import GroupPlan

KEEP_LABEL = "Keep (recommended until backups are set up)"
# Keys phase 9 (verify) writes into ``phases.verify.detail`` (see the ADR).
MANIFEST_OK = "manifest_ok"
RESTIC_VERIFIED = "restic_verified"


@dataclass(frozen=True)
class GateResult:
    hash_ok: bool
    backup_ok: bool
    clients_ok: bool
    reasons: tuple[str, ...]

    @property
    def enabled(self) -> bool:
        return self.hash_ok and self.backup_ok and self.clients_ok


def evaluate(group: GroupPlan, state: InstallState) -> GateResult:
    detail = state.phases["verify"].detail
    reasons: list[str] = []
    hash_ok = state.phases["verify"].status == "done" and detail.get(MANIFEST_OK) is True \
        and group.intact
    if not hash_ok:
        bad = sum(1 for i in group.items if not i.intact)
        reasons.append(f"{bad} file(s) differ from the server copy" if bad
                       else "the server has not confirmed the uploaded files yet")
    backup_ok = group.kind == "config_entries" or (
        state.owner.backup not in (None, "none") and detail.get(RESTIC_VERIFIED) is True)
    if not backup_ok:
        reasons.append("no verified off-site backup yet")
    recs = [c for c in state.clients if applies(c.client, state.target.mode)]
    clients_ok = bool(recs) and all(c.verified for c in recs)
    if not clients_ok:
        missing = [c.client for c in recs if not c.verified]
        reasons.append("not every AI app reached SelfMCP yet"
                       + (f" ({', '.join(missing)})" if missing else ""))
    return GateResult(hash_ok, backup_ok, clients_ok, tuple(reasons))


def record(group: GroupPlan, gate: GateResult) -> CleanupGroup:
    return CleanupGroup(group=group.group, items=len(group.items), bytes=group.bytes,
                        enabled=gate.enabled)
