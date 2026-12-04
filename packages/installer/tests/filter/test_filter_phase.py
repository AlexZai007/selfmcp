"""Phase 7 with a scripted wizard: review form without values, defaults, plan file."""

import asyncio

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
    fx = materialize("macos", tmp_path / "fx")
    phase = _phase(fx, tmp_path)
    keep = {}

    def answer(form):
        field = form.field("move")
        ro = [c.value for c in field.choices if "looks random" in c.label]
        picked = tuple(v for v in field.default if v != field.default[0]) + tuple(ro)
        keep["dropped"], keep["ro"] = field.default[0], ro
        return Answers(form.id, {"move": picked})

    new = asyncio.run(phase.run(new_state(), FakeWizard(answers={"filter.review": answer})))
    plan = phase.last
    moved = {h.id for h in plan.hits() if h.move}
    assert keep["dropped"] not in moved and set(keep["ro"]) <= moved
    assert new.filter is not None and new.filter.report_only == 1


def test_no_form_when_nothing_found(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    phase = FilterPhase({"HOME": str(home)}, tmp_path / "selfmcp")
    ui = FakeWizard()
    new = asyncio.run(phase.run(new_state(), ui))
    assert ui.asked == [] and new.filter is not None and new.filter.detections == 0
    assert review_form(FilterPlan()) is None
    assert new.filter.redaction_map_ref is None
