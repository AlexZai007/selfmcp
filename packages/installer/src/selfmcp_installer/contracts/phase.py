"""Phase protocol and the one step the daemon repeats (ARCH §13.3, PLAN M5 "Interfaces").

A phase is ``check(state) -> bool`` ("already satisfied; skip on resume") and
``run(state, ui) -> state``. ``run`` returns a new state; it raises ``NeedsUser`` for
something only the human can fix (the message is a plain instruction relayed verbatim)
and ``PhaseFailed`` for an error the owner cannot fix by acting. ``step`` encodes how the
daemon (WS-Flow) applies one phase, so every phase is resumable the same way.

``status_line`` is the exact text ``selfmcp-install status`` prints, which the README tells
the installing agent to loop on: ``DONE``, ``NEEDS_USER: <instruction>``,
``RUNNING: <phase> (<n>/13)``, ``FAILED: <phase>: <reason>``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PHASE_ORDER, PhaseId
from selfmcp_installer.contracts.ui import WizardBridge

# ``PhaseRecord.detail`` keys the daemon owns: how many items of the phase did not work
# (``progress.report_problem``), and "run it again even if ``check`` says it holds"
# (``selfmcp-install resume --retry-problems``).
PROBLEMS_KEY = "problems"
RETRY_KEY = "retry"


def reopen_problems(state: InstallState) -> tuple[InstallState, list[PhaseId]]:
    """``resume --retry-problems``: every phase that recorded problems or was skipped
    (by the owner or after an error, not for the mode) runs again."""
    mode = state.skipped_for_mode()
    again: list[PhaseId] = []
    for pid in PHASE_ORDER:
        rec = state.phases[pid]
        if pid in mode:
            continue
        if rec.detail.get(PROBLEMS_KEY) or (rec.status == "skipped" and rec.message):
            detail = {k: v for k, v in rec.detail.items() if k != PROBLEMS_KEY}
            state = state.with_phase(pid, status="pending", message=None,
                                     detail={**detail, RETRY_KEY: True})
            again.append(pid)
    return state, again


class NeedsUser(Exception):
    """Only the human can fix this; ``str(e)`` is the plain instruction."""


class PhaseFailed(Exception):
    """The phase cannot finish; ``str(e)`` is the reason shown in the wizard."""


class Phase(Protocol):
    id: PhaseId

    def check(self, state: InstallState) -> bool:
        """True when the phase's effect already holds (resume skips ``run``). Must not do
        anything the owner would notice; may read local files and the state."""
        ...

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        """Do the phase; return the new state (the step marks it done)."""
        ...


def _now() -> datetime:
    return datetime.now(UTC)


async def step(phase: Phase, state: InstallState, ui: WizardBridge) -> InstallState:
    """Apply one phase: skipped for the mode → ``skipped``; ``check`` true → ``done``
    without running; otherwise ``running`` → ``run`` → ``done``. ``NeedsUser`` and
    ``PhaseFailed`` are recorded on the phase (the daemon saves the state and stops);
    any other exception propagates (a bug, not a status)."""
    pid = phase.id
    if pid in state.skipped_for_mode():
        return state.with_phase(pid, status="skipped", finished_at=_now(), message=None)
    again = bool(state.phases[pid].detail.get(RETRY_KEY))
    if not again and phase.check(state):
        return state.with_phase(pid, status="done", finished_at=_now(), message=None)
    rec = state.phases[pid]
    state = state.with_phase(pid, status="running", attempts=rec.attempts + 1,
                             started_at=_now(), message=None)
    try:
        new = await phase.run(state, ui)
    except NeedsUser as e:
        return state.with_phase(pid, status="needs_user", message=_line(str(e)))
    except PhaseFailed as e:
        return state.with_phase(pid, status="failed", message=_line(str(e)))
    detail = {k: v for k, v in new.phases[pid].detail.items() if k != RETRY_KEY}
    return new.with_phase(pid, status="done", finished_at=_now(), message=None,
                          detail=detail)


async def run_phases(phases: Sequence[Phase], state: InstallState,
                     ui: WizardBridge) -> InstallState:
    """Run phases in ``PHASE_ORDER`` from the first unfinished one; stop at the first
    phase that is not finished afterwards. Phases missing from ``phases`` stop the run
    (``PhaseFailed`` recorded), so a partial set never reports ``DONE``."""
    by_id = {p.id: p for p in phases}
    for pid in PHASE_ORDER:
        if state.phases[pid].status in ("done", "skipped"):
            continue
        phase = by_id.get(pid)
        if phase is None and pid in state.skipped_for_mode():  # e.g. ssh in Local mode
            state = state.with_phase(pid, status="skipped", message=None)
            continue
        if phase is None:
            return state.with_phase(pid, status="failed", message="phase not available")
        state = await step(phase, state, ui)
        if state.phases[pid].status not in ("done", "skipped"):
            return state
    return state


def status_line(state: InstallState) -> str:
    cur = state.current()
    if cur is None:
        return "DONE"
    rec = state.phases[cur]
    if rec.status == "needs_user":
        return f"NEEDS_USER: {rec.message or 'open the installer window and follow it'}"
    if rec.status == "failed":
        return f"FAILED: {cur}: {rec.message or 'unknown error'}"
    return f"RUNNING: {cur} ({PHASE_ORDER.index(cur) + 1}/{len(PHASE_ORDER)})"


def _line(text: str) -> str:
    one = " ".join(text.split())
    return one[:2000] if one else "no details"
