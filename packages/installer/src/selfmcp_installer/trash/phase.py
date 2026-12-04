"""Phase 11: local cleanup to the OS Trash, per group, default **Keep** (ARCH §13.7).

One wizard screen per group with exact counts and bytes, a sync warning for iCloud and
OneDrive, and two choices: Keep (default) and Move to Trash. While a gate does not hold the
Trash choice is disabled (``validate_answers`` refuses it) and the screen says why.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from selfmcp_installer.contracts.state import CleanupGroup, InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.trash.gates import KEEP_LABEL, GateResult, evaluate, record
from selfmcp_installer.trash.groups import GroupPlan
from selfmcp_installer.trash.mover import SYNC_WARNING, Mover


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    v = float(n)
    for unit in ("KB", "MB"):
        v /= 1024
        if v < 1024:
            return f"{v:.1f} {unit}"
    return f"{v / 1024:.1f} GB"


def group_form(g: GroupPlan, gate: GateResult, os_label: str) -> Form:
    lines = [f"{len(g.items)} files, {_size(g.bytes)}. They are already on your server."]
    lines += [SYNC_WARNING[s] for s in sorted(g.sync)]
    if not gate.enabled:
        lines.append("Moving them is not available yet: " + "; ".join(gate.reasons) + ".")
    trash = Choice(value="trash", label=f"Move to the {os_label}",
                   hint="You can put them back from there.", disabled=not gate.enabled)
    keep = Choice(value="keep", label="Keep" if gate.enabled else KEEP_LABEL)
    return Form(id=f"cleanup.{g.group}", phase="cleanup", title=g.title,
                intro=" ".join(lines),
                fields=(FormField(name="choice", kind="choice", label="What to do",
                                  default="keep", choices=(keep, trash)),))


@dataclass
class CleanupPhase:
    groups: Callable[[InstallState], list[GroupPlan]]
    mover: Mover
    id: PhaseId = "cleanup"

    def check(self, state: InstallState) -> bool:
        return False  # always ask: every screen defaults to Keep

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        os_label = "Recycle Bin" if self.mover.os_name == "windows" else "Trash"
        done = {c.group: c for c in state.cleanup}
        out: list[CleanupGroup] = []
        for g in self.groups(state):
            prev = done.get(g.group)
            if prev is not None and prev.choice == "trash" and prev.moved:
                out.append(prev)  # resumed: already moved
                continue
            gate = evaluate(g, state)
            rec = record(g, gate)
            ans = await ui.ask(group_form(g, gate, os_label))
            if ans.text("choice") == "trash" and gate.enabled:
                rep = self.mover.move(g.group, g.items)
                for w in rep.warnings:
                    ui.progress(w)
                for path, why in rep.skipped:
                    ui.progress(f"kept {path.name}: {why}")
                rec = rec.model_copy(update={"choice": "trash", "moved": len(rep.moved)})
                ui.progress(f"{g.title}: {len(rep.moved)} of {len(g.items)} moved to the "
                            f"{os_label}")
            out.append(CleanupGroup.model_validate(rec.model_dump()))
        return state.touch(cleanup=tuple(out))
