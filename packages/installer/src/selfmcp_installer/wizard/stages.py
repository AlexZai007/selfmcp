"""The install as named stages for the wizard's stepper ("Step 6 of 9: Upload your
notes"). Each stage is one or more phases of ``PHASE_ORDER``, in order; a stage whose
phases are all skipped for this install's mode (e.g. an install on the server itself has
no notes to move) is not shown at all."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from selfmcp_installer.contracts.state import FINISHED, InstallState
from selfmcp_installer.contracts.types import PHASE_ORDER, PhaseId

StageStatus = Literal["done", "current", "next", "skipped"]

STAGES: tuple[tuple[str, tuple[PhaseId, ...]], ...] = (
    ("Get ready", ("preflight", "wizard")),
    ("Connect your server", ("ssh", "provision")),
    ("Owner account", ("owner",)),
    ("Scan this computer", ("scan",)),
    ("Review what moves", ("filter",)),
    ("Upload your notes", ("upload", "verify")),
    ("Connect your AI apps", ("clients",)),
    ("Clean up", ("cleanup", "connectors")),
    ("Recovery kit", ("recovery_kit",)),
)
assert tuple(p for _, ps in STAGES for p in ps) == PHASE_ORDER


@dataclass(frozen=True)
class StageView:
    number: int  # 1-based among the shown stages
    name: str
    status: StageStatus


def stage_name(phase: PhaseId | str | None) -> str:
    for name, phases in STAGES:
        if phase in phases:
            return name
    return "Install"


def stages(state: InstallState) -> list[StageView]:
    mode_skips = state.skipped_for_mode()
    cur = state.current()
    out: list[StageView] = []
    for name, phases in STAGES:
        if all(p in mode_skips for p in phases):
            continue
        recs = [state.phases[p] for p in phases if p not in mode_skips]
        status: StageStatus
        if cur in phases:
            status = "current"
        elif all(r.status in FINISHED for r in recs):
            status = ("skipped" if any(r.status == "skipped" for r in recs)
                      else "done")
        else:
            status = "next"
        out.append(StageView(len(out) + 1, name, status))
    return out


def current_stage(views: list[StageView]) -> StageView | None:
    return next((v for v in views if v.status == "current"), None)
