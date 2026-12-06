"""Phase 7 with a scripted wizard: review form without values, defaults, plan file."""

import asyncio
import hashlib

import pytest

from selfmcp_installer.contracts import Answers
from selfmcp_installer.filter import PLAN_FILE, FilterPhase, FilterPlan, review_form
from selfmcp_installer.filter.phase import MASK, MAX_ROWS, ReviewRows
from selfmcp_installer.scan import HostReader
from selfmcp_installer.scan.options import load_options
from selfmcp_installer.testing import FakeWizard, materialize, new_state
from selfmcp_installer.wizard import render

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]


def _phase(fx, tmp_path):
    return FilterPhase(fx.env, tmp_path / "selfmcp", reader=lambda o: HostReader(
        os=o, placeholder=fx.is_placeholder))


@pytest.mark.parametrize("os_name", ["macos", "windows"])
def test_defaults_when_the_wizard_sends_no_choice(tmp_path, os_name):
    fx = materialize(os_name, tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    ui = FakeWizard(answers={"filter.review": lambda form: Answers(form.id, {})})
    state = new_state(os_name)
    new = asyncio.run(phase.run(state, ui))
    (form,) = ui.asked
    text = form.model_dump_json()
    for v in fx.values.values():
        assert v not in text
    s = new.filter
    assert s is not None and s.confirmed == len(fx.truth()) + 1  # hits per file + document
    assert s.report_only == 1 and s.images_review == 2  # IMG_0042 + the HEIC
    assert s.redaction_map_ref == "migration/redaction-map"
    raw = (tmp_path / "selfmcp" / PLAN_FILE).read_text(encoding="utf-8")
    assert FilterPlan.from_json(raw) == phase.last
    assert phase.check(new)


def _files(form):
    """Row name -> the file heading above it."""
    out, head = {}, None
    for f in form.fields:
        if f.view == "file":
            head = f.label
        elif f.view == "pick":
            out[f.name] = head
    return out


def test_owner_choice_is_exact(tmp_path):
    """Every item has its own row: vault one kept string, keep one confirmed hit, skip a
    whole file. A check screen says the result; the plan and the scan choices follow."""
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    seen = {}

    def answer(form):
        rows = [f for f in form.fields if f.view == "pick"]
        assert rows and all(f.group and f.group.startswith("Show details") for f in rows)
        texts = [r for r in rows if r.name.startswith("d")]
        vault = [r for r in texts if r.default == "vault"]
        kept = [r for r in texts if r.default == "keep"]
        file_of = _files(form)
        files: dict[str, list[str]] = {}
        for r in vault:
            files.setdefault(file_of[r.name], []).append(r.name)
        skip_file = next(f for f, names in files.items() if len(names) == 1)
        keep_one = next(r for r in vault if file_of[r.name] != skip_file)
        seen.update(kept=kept[0].name, keep=keep_one.name, rel=skip_file)
        return Answers(form.id, {kept[0].name: "vault", keep_one.name: "keep",
                                 files[skip_file][0]: "skip"})

    ui = FakeWizard(answers={"filter.review": answer, "filter.check": {"next": "ok"}})
    new = asyncio.run(phase.run(new_state(), ui))
    plan = phase.last
    moved = {h.id for h in plan.hits() if h.move}
    assert seen["kept"] in moved and seen["keep"] not in moved
    assert seen["rel"] not in {f.rel for f in plan.files}
    assert seen["rel"] in load_options(tmp_path / "selfmcp").skip
    check = ui.asked[1]
    assert check.id == "filter.check" and "1 file stays only on this computer" in check.intro
    assert f"{len(moved) + sum(i.move for i in plan.images)} items move" in check.intro
    assert new.filter is not None and new.filter.confirmed == len(moved) + 1
    assert {r.name for r in ReviewRows.of(plan).rows} <= {f.name for f in ui.asked[0].fields}


def test_change_goes_back_with_the_choices_kept(tmp_path):
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    picks = []

    def answer(form):
        row = next(f for f in form.fields if f.view == "pick" and f.name.startswith("d"))
        picks.append(row.default)
        return Answers(form.id, {row.name: "keep"})

    ui = FakeWizard(answers={"filter.review": [answer, answer],
                             "filter.check": [{"next": "change"}, {"next": "ok"}]})
    asyncio.run(phase.run(new_state(), ui))
    assert picks == ["vault", "keep"]  # the second screen starts at the owner's choice


def test_untouched_review_has_no_check_screen(tmp_path):
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    ui = FakeWizard(answers={"filter.review": lambda form: Answers(form.id, {
        f.name: f.default for f in form.fields if f.view == "pick"})})
    asyncio.run(phase.run(new_state(), ui))
    assert [f.id for f in ui.asked] == ["filter.review"]


def test_review_is_short_on_a_noisy_home(tmp_path):
    """Thousands of random-looking strings: the top stays a few lines of counts; the
    details list them one line per file above MAX_ROWS (ADR 0103)."""
    fx = materialize("macos", tmp_path / "fx", images=False)
    notes = fx.path(fx.expected["vaults"][0]["path"])
    for i in range(60):
        (notes / f"ids-{i}.md").write_text("\n".join(
            f"id: {hashlib.sha256(f'{i}-{j}'.encode()).hexdigest()[:24]}Aa1"
            for j in range(40)) + "\n")
    phase = _phase(fx, tmp_path)
    asyncio.run(phase.run(new_state(), FakeWizard(answers={"filter.review": {}})))
    plan = phase.last
    assert sum(h.detection.report_only for h in plan.hits()) > MAX_ROWS
    form = review_form(plan)
    assert len(form.intro.splitlines()) <= 5 and "random-looking strings in 6" in form.intro
    kept = [f for f in form.fields if f.name.startswith("g")]
    assert 60 <= len(kept) <= 70 and "one line per file" in (kept[0].group or "")
    assert all(not h.move for h in plan.hits() if h.detection.report_only)


def test_values_are_masked_in_the_page(tmp_path):
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    ui = FakeWizard(answers={"filter.review": {}})
    asyncio.run(phase.run(new_state(), ui))
    html = render.render_form(ui.asked[0], csrf="x")
    for v in fx.values.values():
        assert v not in html
    assert MASK in html and "line 3<" in html and "<details" in html


def test_no_form_when_nothing_found(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    phase = FilterPhase({"HOME": str(home)}, tmp_path / "selfmcp")
    ui = FakeWizard()
    new = asyncio.run(phase.run(new_state(), ui))
    assert ui.asked == [] and new.filter is not None and new.filter.detections == 0
    assert review_form(FilterPlan()) is None
    assert new.filter.redaction_map_ref is None
