"""Phase 11: local cleanup to the OS Trash, per group, default **Keep** (ARCH §13.7).

One wizard screen per group with exact counts and bytes, a sync warning for iCloud and
OneDrive, and two choices: Keep (default) and Move to Trash. While a gate does not hold the
Trash choice is disabled (``validate_answers`` refuses it) and the screen says why.

The AI's instructions (``~/.claude/CLAUDE.md``, Codex ``AGENTS.md``) get a third choice,
the default: "Make SelfMCP your AI's memory" rewrites the file to a short marked block
(``clients.instructions``; the old file is backed up and ``rollback-clients`` restores
it). It needs only the server copy to be confirmed, not the backup or client gates.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from selfmcp_installer.clients import instructions
from selfmcp_installer.contracts.state import CleanupGroup, InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.trash.gates import KEEP_LABEL, GateResult, evaluate, record
from selfmcp_installer.trash.groups import GroupPlan
from selfmcp_installer.trash.mover import SYNC_WARNING, Mover

# cleanup group -> (app, screen title) for the AI's instructions files
INSTRUCTIONS: dict[str, tuple[instructions.App, str]] = {
    "claude-md": ("claude_code", "Your AI's instructions (CLAUDE.md)"),
    "codex-agents-md": ("codex", "Your AI's instructions for Codex (AGENTS.md)"),
}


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
    if g.group in INSTRUCTIONS:
        return instructions_form(g, gate, os_label)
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


def instructions_form(g: GroupPlan, gate: GateResult, os_label: str) -> Form:
    app, title = INSTRUCTIONS[g.group]
    name = instructions.FILE_NAME[app]
    who = "Claude Code" if app == "claude_code" else "Codex"
    memory_ok = g.intact
    lines = [f"{name} tells {who} who you are and how to work. A copy is already on your "
             f"server, in your notes at {instructions.NOTE_PATH[app]}.",
             f"Recommended: add the short text below at the top of {name}; your own text "
             f"stays under it. Then {who} uses your server as its memory: it reads your "
             "profile from there and saves new facts there, so every AI app shares one "
             "memory.",
             f"Your old {name} is saved first, and selfmcp-install rollback-clients puts "
             "it back."]
    lines += [SYNC_WARNING[s] for s in sorted(g.sync)]
    if not memory_ok:
        lines.append("Replacing it is not available yet: the server has not confirmed "
                     "its copy.")
    if not gate.enabled:
        lines.append(f"Moving it to the {os_label} is not available yet: "
                     + "; ".join(gate.reasons) + ".")
    choices = (
        Choice(value="memory", label="Make SelfMCP your AI's memory (recommended)",
               hint=f"adds a short block on top of {name}; a copy is saved first", disabled=not memory_ok),
        Choice(value="keep", label=f"Keep {name} as it is"),
        Choice(value="trash", label=f"Move {name} to the {os_label}",
               hint="You can put it back from there.", disabled=not gate.enabled))
    return Form(id=f"cleanup.{g.group}", phase="cleanup", title=title,
                intro="\n".join(lines), fields=(
                    FormField(name="choice", kind="choice", label="What to do",
                              default="memory" if memory_ok else "keep", choices=choices),
                    FormField(name="preview", kind="info", view="preview",
                              label=f"Added on top of {name}", default=instructions.block(app),
                              show_when="choice=memory" if memory_ok else None,
                              help="The marked lines can be updated by a later install "
                                   "or deleted by hand.")))


@dataclass
class CleanupPhase:
    groups: Callable[[InstallState], list[GroupPlan]]
    mover: Mover
    id: PhaseId = "cleanup"

    def check(self, state: InstallState) -> bool:
        return False  # always ask: every screen defaults to Keep (instructions: memory)

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        os_label = "Recycle Bin" if self.mover.os_name == "windows" else "Trash"
        done = {c.group: c for c in state.cleanup}
        out: list[CleanupGroup] = []
        for g in self.groups(state):
            prev = done.get(g.group)
            if prev is not None and ((prev.choice == "trash" and prev.moved)
                                     or prev.choice == "memory"):
                out.append(prev)  # resumed: already moved or rewritten
                continue
            gate = evaluate(g, state)
            rec = record(g, gate)
            ans = await ui.ask(group_form(g, gate, os_label))
            choice = ans.text("choice")
            if choice == "trash" and gate.enabled:
                rep = self.mover.move(g.group, g.items)
                for w in rep.warnings:
                    ui.progress(w)
                for path, why in rep.skipped:
                    ui.progress(f"kept {path.name}: {why}")
                rec = rec.model_copy(update={"choice": "trash", "moved": len(rep.moved)})
                ui.progress(f"{g.title}: {len(rep.moved)} of {len(g.items)} moved to the "
                            f"{os_label}")
            elif choice == "memory" and g.group in INSTRUCTIONS and g.intact:
                rec = self._adopt(g, rec, ui)
            out.append(CleanupGroup.model_validate(rec.model_dump()))
        return state.touch(cleanup=tuple(out))

    def _adopt(self, g: GroupPlan, rec: CleanupGroup, ui: WizardBridge) -> CleanupGroup:
        app, _title = INSTRUCTIONS[g.group]
        name = instructions.FILE_NAME[app]
        try:
            for item in g.items:
                done = instructions.adopt(item.path, app, self.mover.selfmcp_dir)
                ui.progress(f"{name} now points your AI at SelfMCP; the old one is saved "
                            f"in {done.backup}")
        except OSError as e:
            ui.progress(f"{name} was kept as it is: {e.strerror or e}")
            return rec
        return rec.model_copy(update={"choice": "memory"})
