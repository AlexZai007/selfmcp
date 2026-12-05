"""Phase 7 "filter" (ARCH §13.3, §13.6): detect, let the owner review, store the plan.

The review is one short screen of counts with "accept the suggestions" (ADR 0103); "let
me choose" lists files, never single hits or values: confirmed hits per file (ticked),
random-looking strings for the busiest files and one line for the rest (not ticked, O20),
and each image. A missing answer keeps the defaults (a wizard that drops the field must
not leave secrets in the upload). The plan (no values) is written to
``~/.selfmcp/filter-plan.json``; the upload phase turns it into vault items with
``selfmcp_installer.redaction.build``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.filter.ocr import OcrEngine
from selfmcp_installer.filter.plan import (
    KIND_LABEL,
    PLAN_FILE,
    FilterPlan,
    PlannedHit,
    PlannedImage,
    run_filter,
)
from selfmcp_installer.scan.options import load_options
from selfmcp_installer.scan.phase import write_own_file
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import scan

REVIEW_FORM = "filter.review"
FILES_FORM = "filter.review.files"
TOP_RANDOM = 25  # files listed one by one for random-looking strings; the rest is one line
ACCEPT, CHOOSE = "accept", "choose"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _kinds(hits: list[PlannedHit]) -> str:
    c = Counter(KIND_LABEL[h.detection.kind] for h in hits)
    return ", ".join(f"{k} x{n}" if n > 1 else k for k, n in c.most_common(4))


@dataclass(frozen=True)
class ReviewGroups:
    """The review by file (ADR 0103): what the filter is sure about (moved by default),
    random-looking strings (kept by default; the busiest files one by one, the rest as
    one line) and images. ``ids`` maps a choice value to the hit ids it stands for."""

    sure: tuple[tuple[str, str, tuple[str, ...]], ...]  # (value, label, hit ids)
    random: tuple[tuple[str, str, tuple[str, ...]], ...]
    images: tuple[PlannedImage, ...]
    random_files: int = 0

    @classmethod
    def of(cls, plan: FilterPlan, top: int = TOP_RANDOM) -> ReviewGroups:
        sure, rnd = [], []
        for n, f in enumerate(plan.files):
            moved = [h for h in f.hits if not h.detection.report_only]
            ro = [h for h in f.hits if h.detection.report_only]
            if moved:
                sure.append((f"s{n}", f"{f.rel}: {_kinds(moved)}"[:200],
                             tuple(h.id for h in moved)))
            if ro:
                rnd.append((f"r{n}", f.rel, tuple(h.id for h in ro)))
        rnd.sort(key=lambda g: (-len(g[2]), g[1]))
        listed = [(v, f"{rel}: {_plural(len(ids), 'random-looking string')}"[:200], ids)
                  for v, rel, ids in rnd[:top]]
        rest = rnd[top:]
        if rest:
            ids = tuple(i for g in rest for i in g[2])
            listed.append(("r_rest", f"All other random-looking strings ({len(ids)} in "
                           f"{_plural(len(rest), 'file')})", ids))
        return cls(tuple(sure), tuple(listed), plan.images, len(rnd))

    def suggested(self, plan: FilterPlan) -> list[str]:
        return [h.id for h in plan.hits() if h.move] + [i.id for i in self.images if i.move]

    def expand(self, values: tuple[str, ...]) -> list[str]:
        by = {v: ids for v, _l, ids in (*self.sure, *self.random)}
        out: list[str] = []
        for v in values:
            out += list(by.get(v, (v,)))  # an image id stands for itself
        return out


def review_form(plan: FilterPlan) -> Form | None:
    """One short screen: what was found, in counts, and "accept the suggestions"."""
    g = ReviewGroups.of(plan)
    if not (g.sure or g.random or g.images):
        return None
    sure = sum(len(ids) for _v, _l, ids in g.sure)
    rnd = sum(len(ids) for _v, _l, ids in g.random)
    docs = sum(i.move for i in g.images)
    lines = []
    if sure:
        lines.append(f"{_plural(sure, 'password, key or personal number')} in "
                     f"{_plural(len(g.sure), 'file')}: moved to your vault; the text keeps "
                     "a vault reference and can be restored any time.")
    if docs:
        lines.append(f"{_plural(docs, 'image')} that look like identity documents: moved "
                     "to your vault.")
    if rnd:
        lines.append(f"{_plural(rnd, 'random-looking string')} in "
                     f"{_plural(g.random_files, 'file')}: left as they are (mostly IDs, hashes and "
                     "links).")
    if len(g.images) > docs:
        lines.append(f"{_plural(len(g.images) - docs, 'image')} might be documents: left "
                     "as they are.")
    return Form(id=REVIEW_FORM, phase="filter", title="Passwords and keys in your notes",
                intro="\n".join(lines) + "\nValues are never shown here.",
                submit="Continue",
                fields=(FormField(name="mode", kind="choice", label="What to do",
                                  required=False, default=ACCEPT, choices=(
                                      Choice(value=ACCEPT,
                                             label="Accept the suggestions (recommended)"),
                                      Choice(value=CHOOSE,
                                             label="Let me choose file by file"))),))


def files_form(plan: FilterPlan) -> Form:
    g = ReviewGroups.of(plan)
    choices: list[Choice] = []
    default: list[str] = []
    for v, label, _ids in g.sure:
        choices.append(Choice(value=v, label=label, hint="move to the vault"))
        default.append(v)
    for v, label, _ids in g.random:
        choices.append(Choice(value=v, label=label,
                              hint="looks random; tick only if it is a password"))
    for i in g.images:
        hint = "looks like an identity document" if i.verdict.decision == "document" \
            else "might be an identity document"
        choices.append(Choice(value=i.id, label=f"{KIND_LABEL['identity_document']}: "
                              f"{i.rel}"[:200], hint=hint))
        if i.move:
            default.append(i.id)
    return Form(id=FILES_FORM, phase="filter", title="Choose file by file",
                intro="Ticked files: their passwords, keys and personal numbers move to "
                      "your vault. Values are never shown here.",
                submit="Move ticked items",
                fields=(FormField(name="move", kind="multi_choice", label="Files",
                                  required=False, choices=tuple(choices),
                                  default=tuple(default)),))


async def review(plan: FilterPlan, ui: WizardBridge) -> FilterPlan:
    """The owner's choices applied to ``plan``; a missing answer keeps the suggestions."""
    form = review_form(plan)
    if form is None:
        return plan
    ans = await ui.ask(form)
    if (ans.picked("mode") or (ACCEPT,))[0] != CHOOSE:
        return plan
    g = ReviewGroups.of(plan)
    ans2 = await ui.ask(files_form(plan))
    if ans2.values.get("move") is None:
        return plan
    return plan.with_choices(g.expand(ans2.picked("move")))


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
        plan = await review(plan, ui)
        self.last = plan
        write_own_file(self.selfmcp_dir / PLAN_FILE, plan.to_json())
        s = plan.summary()
        ui.progress(f"{s.confirmed} item(s) will move to the vault, "
                    f"{s.report_only} kept for you to check")
        return state.touch(filter=s)
