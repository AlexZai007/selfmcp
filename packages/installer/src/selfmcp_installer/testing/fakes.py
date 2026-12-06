"""Fakes for the M5 contracts (ADR 0061): a scripted wizard, a scripted phase, a state
factory. Used by every installer workstream's unit tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser, PhaseFailed
from selfmcp_installer.contracts.state import InstallState, Target
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import Answers, AnswerValue, Form, validate_answers

ScriptedAnswer = Mapping[str, AnswerValue | SecretStr] | Callable[[Form], Answers]


class UnscriptedForm(AssertionError):
    pass


@dataclass
class FakeWizard:
    """``WizardBridge`` for tests. ``answers[form_id]`` is a mapping (``SecretStr`` values
    go to ``secrets``) or a callable; a list scripts repeated asks of one form in order.
    Every answer passes ``validate_answers``, as in the real wizard."""

    answers: dict[str, ScriptedAnswer | list[ScriptedAnswer]] = field(default_factory=dict)
    asked: list[Form] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)
    problems: list[tuple[str, str, str]] = field(default_factory=list)  # item, reason, fix
    meters: list[Any] = field(default_factory=list)
    # needs_user returns at once (owner "fixed it") unless this raises it on to the step
    resolve_needs_user: bool = True

    async def ask(self, form: Form) -> Answers:
        self.asked.append(form)
        script = self.answers.get(form.id)
        if isinstance(script, list):
            if not script:
                raise UnscriptedForm(f"no more answers scripted for {form.id}")
            script = script.pop(0)
        if script is None:
            raise UnscriptedForm(f"no answers scripted for form {form.id!r}")
        if callable(script):
            ans = script(form)
        else:
            values = {k: v for k, v in script.items() if not isinstance(v, SecretStr)}
            secrets = {k: v for k, v in script.items() if isinstance(v, SecretStr)}
            ans = Answers(form.id, values, secrets)
        return validate_answers(form, ans)

    def progress(self, line: str) -> None:
        self.lines.append(line)

    def problem(self, *, item: str, reason: str, fix: str) -> None:
        """``progress.report_problem``: one item did not work, the phase goes on."""
        self.problems.append((item, reason, fix))

    def show_meter(self, meter: Any) -> None:
        if meter is not None:
            self.meters.append(meter)

    async def needs_user(self, msg: str) -> None:
        self.needs.append(msg)
        if not self.resolve_needs_user:
            raise NeedsUser(msg)


@dataclass
class ScriptedPhase:
    """A ``Phase`` whose behaviour is data: ``satisfied`` for ``check``; ``run`` applies
    ``update`` (fields for ``InstallState.touch``) or raises per ``outcome``."""

    id: PhaseId
    satisfied: bool = False
    outcome: str = "ok"  # ok | needs_user | failed | crash
    message: str = "open ports 80 and 443 in your provider's firewall"
    update: Mapping[str, Any] = field(default_factory=dict)
    detail: Mapping[str, str | int | bool | None] = field(default_factory=dict)
    runs: int = 0

    def check(self, state: InstallState) -> bool:
        return self.satisfied

    async def run(self, state: InstallState, ui: Any) -> InstallState:
        self.runs += 1
        ui.progress(f"{self.id}: running")
        if self.outcome == "needs_user":
            raise NeedsUser(self.message)
        if self.outcome == "failed":
            raise PhaseFailed(self.message)
        if self.outcome == "crash":
            raise RuntimeError("bug")
        new = state.touch(**self.update) if self.update else state
        if self.detail:
            new = new.with_phase(self.id, detail=dict(self.detail))
        return new


def new_state(os_name: OsName = "macos", *, mode: str = "cloud",
              host: str = "203.0.113.10", **kw: Any) -> InstallState:
    """A fresh state (documentation-range IP, RFC 5737)."""
    target = Target(mode=mode, host=host if mode == "cloud" else None,  # type: ignore[arg-type]
                    local_port=None if mode == "cloud" else 8765)
    return InstallState(installer_version="0.1.0.dev0", os=os_name, target=target, **kw)
