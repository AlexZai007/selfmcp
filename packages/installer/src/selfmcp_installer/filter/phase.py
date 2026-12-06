"""Phase 7 "filter" (ARCH §13.3, §13.6): detect, let the owner review, store the plan.

The review is one short screen of counts (ADR 0103); "Show details" lists every item,
never a value: type, file, line, a masked length, and Vault / Keep / Skip file, starting
at the suggestion (confirmed hits and documents to the vault; random-looking strings and
maybe-documents kept, O20). "Skip file" leaves that file on this computer (saved in the
scan choices, so the upload never reads it). A changed review gets a short check screen
with the result in numbers. A missing answer keeps the suggestion (a wizard that drops
the field must not leave secrets in the upload). The plan (no values) is written to
``~/.selfmcp/filter-plan.json``; the upload phase turns it into vault items with
``selfmcp_installer.redaction.build``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import AnswerValue, Choice, Form, FormField, WizardBridge
from selfmcp_installer.filter.ocr import OcrEngine
from selfmcp_installer.filter.plan import (
    KIND_LABEL,
    PLAN_FILE,
    FilterPlan,
    PlannedHit,
    run_filter,
)
from selfmcp_installer.scan.options import ScanOptions, load_options, save_options
from selfmcp_installer.scan.phase import write_own_file
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import scan

REVIEW_FORM = "filter.review"
CHECK_FORM = "filter.check"
MAX_ROWS = 1000  # kept strings above this are listed one line per file, not one by one
VAULT, KEEP, SKIP = "vault", "keep", "skip"
MASK = "•" * 8


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _short(rel: str, room: int = 150) -> str:
    return rel if len(rel) <= room else "…" + rel[-(room - 1):]


@dataclass(frozen=True)
class Row:
    """One line of the review: a field name, what it stands for and its suggestion."""

    name: str  # form field: a hit id ("d12"), an image id ("i3") or a file line ("g4")
    label: str
    help: str
    hits: tuple[str, ...]  # hit ids (empty for an image)
    rel: str  # the file it is in ("Skip file" leaves this file on the computer)
    suggested: str  # VAULT or KEEP
    image: bool = False


@dataclass(frozen=True)
class ReviewRows:
    """Every review line: what goes to the vault and what stays for checking, one line
    each, never a value. Above ``MAX_ROWS`` kept strings those are one line per file."""

    vault: tuple[Row, ...]
    kept: tuple[Row, ...]
    per_file: bool = False

    @classmethod
    def of(cls, plan: FilterPlan, max_rows: int = MAX_ROWS) -> ReviewRows:
        vault: list[Row] = []
        kept: list[Row] = []
        per_file = sum(h.detection.report_only for h in plan.hits()) > max_rows
        for n, f in enumerate(plan.files):
            ro: list[PlannedHit] = []
            for h, line in zip(f.hits, f.lines, strict=True):
                d = h.detection
                row = Row(h.id, f"{KIND_LABEL[d.kind]} (line {line})",
                          f"{MASK} {_plural(d.length, 'character')}", (h.id,), f.rel,
                          VAULT if h.move else KEEP)
                if not d.report_only:
                    vault.append(row)
                elif per_file:
                    ro.append(h)
                else:
                    kept.append(row)
            if ro:
                kept.append(Row(f"g{n}", _plural(len(ro), "random-looking string"),
                                "Mostly IDs, hashes and links.",
                                tuple(h.id for h in ro), f.rel,
                                VAULT if all(h.move for h in ro) else KEEP))
        for i in plan.images:
            doc = i.verdict.decision == "document"
            row = Row(i.id, KIND_LABEL["identity_document"],
                      "Looks like an identity document." if doc
                      else "Might be an identity document.", (), i.rel,
                      VAULT if i.move else KEEP, image=True)
            (vault if doc else kept).append(row)
        return cls(tuple(vault), tuple(kept), per_file)

    @property
    def rows(self) -> tuple[Row, ...]:
        return (*self.vault, *self.kept)


@dataclass(frozen=True)
class Review:
    """The owner's answer: ids moved to the vault and files left on this computer."""

    move: tuple[str, ...]
    skip: tuple[str, ...]  # rel paths
    kept: int  # items left in the notes as they are

    def lines(self) -> list[str]:
        def verb(n: int, word: str) -> str:
            return word + ("s" if n == 1 else "")

        n_move, n_skip = len(self.move), len(self.skip)
        out = [f"{_plural(n_move, 'item')} {verb(n_move, 'move')} to your vault; the notes "
               "keep a vault reference.",
               f"{_plural(self.kept, 'item')} {verb(self.kept, 'stay')} in your notes as "
               "they are."]
        if self.skip:
            names = ", ".join(r.rsplit("/", 1)[-1] for r in self.skip[:6])
            more = f" and {n_skip - 6} more" if n_skip > 6 else ""
            out.append(f"{_plural(n_skip, 'file')} {verb(n_skip, 'stay')} only on this "
                       f"computer: {names}{more}.")
        return out


def _row_field(r: Row, group: str) -> FormField:
    return FormField(
        name=r.name, kind="choice", required=False, default=r.suggested, view="pick",
        group=group, label=r.label[:200], help=r.help,
        choices=(Choice(value=VAULT, label="Vault", hint="move it to your vault"),
                 Choice(value=KEEP, label="Keep as is" if r.image else "Keep in note",
                        hint="leave it where it is"),
                 Choice(value=SKIP, label="Skip file",
                        hint="leave this whole file on this computer only")))


def review_form(plan: FilterPlan,
                prev: Mapping[str, AnswerValue] | None = None) -> Form | None:
    """One screen: what was found, in counts; "Show details" lists every item."""
    rr = ReviewRows.of(plan)
    if not rr.rows:
        return None
    sure = sum(len(r.hits) for r in rr.vault if not r.image)
    sure_files = len({r.rel for r in rr.vault if not r.image})
    rnd = sum(len(r.hits) for r in rr.kept if not r.image)
    rnd_files = len({r.rel for r in rr.kept if not r.image})
    docs = sum(r.image for r in rr.vault)
    maybe = sum(r.image for r in rr.kept)
    lines = []
    if sure:
        lines.append(f"{_plural(sure, 'password, key or personal number')} in "
                     f"{_plural(sure_files, 'file')}: moved to your vault; the text keeps "
                     "a vault reference and can be restored any time.")
    if docs:
        like = "looks like an identity document" if docs == 1 \
            else "look like identity documents"
        lines.append(f"{_plural(docs, 'image')} that {like}: moved to your vault.")
    if rnd:
        lines.append(f"{_plural(rnd, 'random-looking string')} in "
                     f"{_plural(rnd_files, 'file')}: left as they are (mostly IDs, hashes "
                     "and links).")
    if maybe:
        lines.append(f"{_plural(maybe, 'image')} might be documents: left as they are.")
    fields: list[FormField] = []

    def listed(rows: tuple[Row, ...], g: str) -> list[FormField]:
        out: list[FormField] = []
        last = None
        for r in rows:
            if r.rel != last:  # the file once, then its items
                out.append(FormField(name=f"h{len(fields) + len(out)}", kind="info",
                                     label=_short(r.rel, 190), group=g, view="file"))
                last = r.rel
            out.append(_row_field(r, g))
        return out

    if rr.vault:
        fields += listed(rr.vault, f"Show details: {_plural(len(rr.vault), 'item')} "
                                   "going to your vault")
    if rr.kept:
        fields += listed(rr.kept, f"Show details: {_plural(rnd + maybe, 'item')} kept "
                                  "for you to check"
                                  + (" (one line per file)" if rr.per_file else ""))
    if prev:
        fields = [f.model_copy(update={"default": prev.get(f.name, f.default)})
                  for f in fields]
    return Form(id=REVIEW_FORM, phase="filter", title="Passwords and keys in your notes",
                intro="\n".join(lines) + "\nValues are never shown here. To change "
                      "anything, open the details. Vault: the value moves to your vault. "
                      "Keep: the text stays as it is. Skip file: the whole file stays on "
                      "this computer.",
                submit="Continue", fields=tuple(fields))


def read_review(plan: FilterPlan, values: Mapping[str, AnswerValue]) -> Review:
    """Answers to vault ids and skipped files; a missing answer keeps the suggestion."""
    rr = ReviewRows.of(plan)
    picked = {r.name: values.get(r.name) or r.suggested for r in rr.rows}
    skip = sorted({r.rel for r in rr.rows if picked[r.name] == SKIP})
    move: list[str] = []
    kept = 0
    for r in rr.rows:
        if r.rel in skip:
            continue
        ids = r.hits or (r.name,)
        if picked[r.name] == VAULT:
            move += ids
        elif not r.image:
            kept += len(ids)
    return Review(tuple(move), tuple(skip), kept)


def check_form(review: Review) -> Form:
    return Form(id=CHECK_FORM, phase="filter", title="Check your choices",
                intro="\n".join(review.lines()),
                fields=(FormField(name="next", kind="choice", label="Is this right?",
                                  default="ok", required=False, choices=(
                                      Choice(value="ok", label="Yes, continue"),
                                      Choice(value="change",
                                             label="No, let me change it"))),),
                submit="Continue")


def _without(plan: FilterPlan, skip: set[str]) -> FilterPlan:
    """The plan without the files the owner leaves here (never read again later)."""
    if not skip:
        return plan
    return replace(plan, files=tuple(f for f in plan.files if f.rel not in skip),
                   images=tuple(i for i in plan.images if i.rel not in skip),
                   image_hashes=tuple(h for h in plan.image_hashes if h[0] not in skip))


async def review(plan: FilterPlan, ui: WizardBridge) -> tuple[FilterPlan, tuple[str, ...]]:
    """The owner's choices applied to ``plan``, and the files to leave here. When they
    differ from the suggestions, a short check screen says the result in numbers."""
    form = review_form(plan)
    if form is None:
        return plan, ()
    suggested = {r.name: r.suggested for r in ReviewRows.of(plan).rows}
    while True:
        values = dict((await ui.ask(form)).values)
        if all((values.get(k) or v) == v for k, v in suggested.items()):
            return plan, ()
        got = read_review(plan, values)
        check = await ui.ask(check_form(got))
        if (check.picked("next") or ("ok",))[0] != "change":
            return _without(plan.with_choices(got.move), set(got.skip)), got.skip
        form = review_form(plan, prev=values) or form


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
        plan, skip = await review(plan, ui)
        if skip:  # the upload scans with these options: the files stay here
            opts = load_options(self.selfmcp_dir) or ScanOptions()
            save_options(self.selfmcp_dir,
                         replace(opts, skip=tuple(sorted({*opts.skip, *skip}))))
        self.last = plan
        write_own_file(self.selfmcp_dir / PLAN_FILE, plan.to_json())
        s = plan.summary()
        ui.progress(f"{s.confirmed} item(s) will move to the vault, "
                    f"{s.report_only} kept for you to check"
                    + (f", {len(skip)} file(s) stay on this computer" if skip else ""))
        return state.touch(filter=s)
