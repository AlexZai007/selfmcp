"""Phase 7 "filter" (ARCH §13.3, §13.6): detect, let the owner review, store the plan.

The review form lists every hit and every document/review image without its value;
confirmed hits and ``document`` images are ticked by default, entropy-only hits and
``review`` images are not (O20). A missing answer keeps the defaults (a wizard that drops
the field must not leave secrets in the upload). The plan (no values) is written to
``~/.selfmcp/filter-plan.json``; the upload phase turns it into vault items with
``selfmcp_installer.redaction.build``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.filter.ocr import OcrEngine
from selfmcp_installer.filter.plan import KIND_LABEL, PLAN_FILE, FilterPlan, run_filter
from selfmcp_installer.scan.options import load_options
from selfmcp_installer.scan.phase import write_own_file
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import scan

REVIEW_FORM = "filter.review"


def review_form(plan: FilterPlan) -> Form | None:
    choices: list[Choice] = []
    default: list[str] = []
    for f in plan.files:
        for h, line in zip(f.hits, f.lines, strict=True):
            choices.append(Choice(value=h.id, label=h.label(line)))
            if h.move:
                default.append(h.id)
    for i in plan.images:
        hint = "looks like an identity document" if i.verdict.decision == "document" \
            else "might be an identity document: check the thumbnail"
        choices.append(Choice(value=i.id, label=f"{KIND_LABEL['identity_document']}: "
                              f"{i.rel}"[:200], hint=hint))
        if i.move:
            default.append(i.id)
    if not choices:
        return None
    return Form(id=REVIEW_FORM, phase="filter", title="Move sensitive items to the vault",
                intro=("Ticked items are moved to your vault and replaced in the text by a "
                       "vault reference; the original text can be restored at any time. "
                       "Values are not shown here."),
                submit="Move ticked items",
                fields=(FormField(name="move", kind="multi_choice", label="Items",
                                  required=False, choices=tuple(choices),
                                  default=tuple(default)),))


@dataclass
class FilterPhase:
    env: Mapping[str, str]
    selfmcp_dir: Path
    reader: Callable[[OsName], HostReader] = field(default=lambda os_name: HostReader(
        os=os_name))
    ocr_loader: Callable[[int], OcrEngine | None] = lambda _n: None
    extra_vaults: tuple[Path, ...] = ()
    id: PhaseId = "filter"
    last: FilterPlan | None = field(default=None, repr=False)

    def check(self, state: InstallState) -> bool:
        return state.filter is not None and (self.selfmcp_dir / PLAN_FILE).is_file()

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        rd = self.reader(state.os)
        ui.progress("Checking notes and settings for passwords, keys and documents")
        result = scan(state.os, self.env, reader=rd, extra_vaults=self.extra_vaults,
                      options=load_options(self.selfmcp_dir))
        plan = run_filter(result, rd, ocr_loader=self.ocr_loader)
        form = review_form(plan)
        if form is not None:
            answers = await ui.ask(form)
            picked = answers.values.get("move")
            if picked is not None:
                plan = plan.with_choices(answers.picked("move"))
        self.last = plan
        write_own_file(self.selfmcp_dir / PLAN_FILE, plan.to_json())
        s = plan.summary()
        ui.progress(f"{s.confirmed} item(s) will move to the vault, "
                    f"{s.report_only} kept for you to check")
        return state.touch(filter=s)
