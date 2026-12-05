"""Phase 7 with a scripted wizard: review form without values, defaults, plan file."""

import asyncio
import hashlib

import pytest

from selfmcp_installer.contracts import Answers
from selfmcp_installer.filter import PLAN_FILE, FilterPhase, FilterPlan, review_form
from selfmcp_installer.scan import HostReader
from selfmcp_installer.testing import FakeWizard, materialize, new_state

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


def test_owner_choice_is_exact(tmp_path):
    """"Let me choose": files, not hits; untick one file, tick the random strings."""
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    keep = {}

    def answer(form):
        field = form.field("move")
        ro = [c.value for c in field.choices if c.value.startswith("r")]
        picked = tuple(v for v in field.default if v != field.default[0]) + tuple(ro)
        keep["dropped"], keep["ro"] = field.default[0], ro
        return Answers(form.id, {"move": picked})

    ui = FakeWizard(answers={"filter.review": {"mode": "choose"},
                             "filter.review.files": answer})
    new = asyncio.run(phase.run(new_state(), ui))
    plan = phase.last
    moved = {h.id for h in plan.hits() if h.move}
    n = int(keep["dropped"][1:])
    assert not {h.id for h in plan.files[n].hits} & moved
    assert keep["ro"] and all(
        h.id in moved for h in plan.hits() if h.detection.report_only)
    assert new.filter is not None and new.filter.report_only == 1


def test_review_is_short_on_a_noisy_home(tmp_path):
    """Thousands of random-looking strings collapse to one screen of counts and at most
    TOP_RANDOM + 1 lines when choosing (ADR 0103)."""
    from selfmcp_installer.filter.phase import TOP_RANDOM, files_form

    fx = materialize("macos", tmp_path / "fx", images=False)
    notes = fx.path(fx.expected["vaults"][0]["path"])
    for i in range(60):
        (notes / f"ids-{i}.md").write_text("\n".join(
            f"id: {hashlib.sha256(f'{i}-{j}'.encode()).hexdigest()[:24]}Aa1"
            for j in range(40)) + "\n")
    phase = _phase(fx, tmp_path)
    asyncio.run(phase.run(new_state(), FakeWizard(answers={"filter.review": {}})))
    plan = phase.last
    assert sum(h.detection.report_only for h in plan.hits()) > 1000
    form = review_form(plan)
    assert len(form.fields) == 1 and "random-looking strings in 6" in form.intro
    random_lines = [c for c in files_form(plan).field("move").choices
                    if c.value.startswith("r")]
    assert len(random_lines) == TOP_RANDOM + 1 and random_lines[-1].value == "r_rest"
    assert all(not h.move for h in plan.hits() if h.detection.report_only)


def test_no_form_when_nothing_found(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    phase = FilterPhase({"HOME": str(home)}, tmp_path / "selfmcp")
    ui = FakeWizard()
    new = asyncio.run(phase.run(new_state(), ui))
    assert ui.asked == [] and new.filter is not None and new.filter.detections == 0
    assert review_form(FilterPlan()) is None
    assert new.filter.redaction_map_ref is None
