"""Scenario files in tests/eval/scenarios: valid, M1 coverage, targets exist."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from selfmcp_eval.fixture.catalog import RENAME_TO, build_catalog
from selfmcp_eval.scenarios import ScenarioError, expand_cases, load_scenarios, parse_scenario

ROOT = Path(__file__).resolve().parents[3]
SCENARIOS = ROOT / "tests" / "eval" / "scenarios"


def test_m1_suite_coverage() -> None:
    found = load_scenarios(SCENARIOS, suite="m1")
    assert len(found) >= 15
    cats = Counter(s.category for s in found)
    want = {"discovery": 4, "negative": 2, "profile": 2, "args": 2, "send": 2, "long_job": 1,
            "live_update": 1, "multi_step": 1}
    for cat, n in want.items():
        assert cats[cat] >= n, cat
    langs = {lang for s in found for lang in s.prompts}
    assert langs == {"en", "ru"}
    assert any("video" in s.prompts.get("en", "") for s in found if s.category == "discovery")


def _tools_in(block: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(block, dict):
        for k, v in block.items():
            if k in ("tool",) and isinstance(v, str):
                out.add(v)
            elif k == "tool_any":
                out.update(v)
            else:
                out |= _tools_in(v)
    elif isinstance(block, list):
        for v in block:
            out |= _tools_in(v)
    return out


def test_every_referenced_tool_exists() -> None:
    known = set(build_catalog().by_canonical()) | {RENAME_TO, "search_tools", "overview"}
    for sc in load_scenarios(SCENARIOS):
        refs = _tools_in(sc.pass_block) | _tools_in(sc.baseline_pass or {})
        if sc.target:
            refs.add(sc.target)
        assert refs <= known, (sc.id, refs - known)


def test_cases_split_by_language() -> None:
    sc = parse_scenario({"id": "x", "category": "discovery",
                         "prompt": {"en": "a", "ru": "б"},
                         "pass": {"all": [{"completed": True}]}})
    assert [c.id for c in expand_cases([sc])] == ["x[en]", "x[ru]"]
    assert [c.id for c in expand_cases([sc], ["ru"])] == ["x[ru]"]


@pytest.mark.parametrize("bad", [
    {"id": "x", "category": "nope", "prompt": {"en": "a"}, "pass": {"all": [{"completed": True}]}},
    {"id": "x", "category": "send", "prompt": {"de": "a"}, "pass": {"all": [{"completed": True}]}},
    {"id": "x", "category": "send", "prompt": {"en": "a"}, "pass": {"all": [{"bogus": {}}]}},
    {"id": "x", "category": "send", "prompt": {"en": "a"},
     "pass": {"all": [{"call": {"status": ["ok"]}}]}},
    {"id": "x", "category": "send", "prompt": {"en": "a"}, "pass": {"all": []}},
    {"id": "x", "category": "send", "prompt": {"en": "a"}, "setup": {"wipe": 1},
     "pass": {"all": [{"completed": True}]}},
    {"id": "x", "category": "send", "prompt": {"en": "a"}, "extra": 1,
     "pass": {"all": [{"completed": True}]}},
])
def test_invalid_scenarios_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ScenarioError):
        parse_scenario(bad)


def test_duplicate_ids_rejected(tmp_path: Path) -> None:
    body = "id: a\ncategory: send\nprompt: {en: hi}\npass: {all: [{completed: true}]}\n"
    (tmp_path / "1.yaml").write_text(body)
    (tmp_path / "2.yaml").write_text(body)
    with pytest.raises(ScenarioError):
        load_scenarios(tmp_path)
