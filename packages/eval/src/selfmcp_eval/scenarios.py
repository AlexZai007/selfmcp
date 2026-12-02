"""Scenario files (``tests/eval/scenarios/*.yaml``): prompt(s), setup, pass predicate.

```yaml
id: discovery-video-en
category: discovery          # see CATEGORIES
suites: [m1]
prompt: {en: "Make a short video of a cat playing the piano."}
setup: {rename_after_calls: 1}   # optional fixture setup
timeout_s: 300
arms: [hub, baseline]            # default both
target: media__veo_create        # tool whose first call ends "hops" counting
pass:
  all: [ {call: {tool: media__veo_create, status: [ok, running, pending_confirmation]}} ]
  any: [ ... ]                    # optional
baseline_pass: { ... }            # optional override for the baseline arm
```
Predicate grammar: see ``predicates.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from selfmcp_eval.predicates import PredicateError, validate_block

Arm = Literal["hub", "baseline"]
Lang = Literal["en", "ru"]
CATEGORIES = ("discovery", "negative", "profile", "args", "send", "long_job", "live_update",
              "multi_step", "skills", "vault_locked")
SETUP_KEYS = {"rename_after_calls"}


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True)
class Scenario:
    id: str
    category: str
    prompts: dict[str, str]
    pass_block: dict[str, Any]
    baseline_pass: dict[str, Any] | None = None
    suites: tuple[str, ...] = ("m1",)
    setup: dict[str, Any] = field(default_factory=dict)
    timeout_s: int = 300
    arms: tuple[str, ...] = ("hub", "baseline")
    target: str | None = None
    path: Path | None = None

    def predicate_for(self, arm: str) -> dict[str, Any]:
        if arm == "baseline" and self.baseline_pass is not None:
            return self.baseline_pass
        return self.pass_block


@dataclass(frozen=True)
class Case:
    """One scenario in one language (a scenario with RU and EN prompts = two cases)."""

    scenario: Scenario
    lang: str

    @property
    def id(self) -> str:
        return f"{self.scenario.id}[{self.lang}]"

    @property
    def prompt(self) -> str:
        return self.scenario.prompts[self.lang]


def parse_scenario(data: dict[str, Any], path: Path | None = None) -> Scenario:
    where = str(path) if path else data.get("id", "?")
    allowed = {"id", "category", "suites", "prompt", "setup", "timeout_s", "arms", "target",
               "pass", "baseline_pass", "description"}
    unknown = set(data) - allowed
    if unknown:
        raise ScenarioError(f"{where}: unknown keys {sorted(unknown)}")
    for key in ("id", "category", "prompt", "pass"):
        if key not in data:
            raise ScenarioError(f"{where}: missing '{key}'")
    if data["category"] not in CATEGORIES:
        raise ScenarioError(f"{where}: category must be one of {CATEGORIES}")
    prompts = data["prompt"]
    if not isinstance(prompts, dict) or not prompts or set(prompts) - {"en", "ru"}:
        raise ScenarioError(f"{where}: prompt must be a map with keys en and/or ru")
    if not all(isinstance(v, str) and v.strip() for v in prompts.values()):
        raise ScenarioError(f"{where}: prompts must be non-empty strings")
    setup = data.get("setup") or {}
    if set(setup) - SETUP_KEYS:
        raise ScenarioError(f"{where}: unknown setup keys {sorted(set(setup) - SETUP_KEYS)}")
    arms = tuple(data.get("arms") or ("hub", "baseline"))
    if set(arms) - {"hub", "baseline"}:
        raise ScenarioError(f"{where}: arms must be hub and/or baseline")
    try:
        validate_block(data["pass"])
        if data.get("baseline_pass") is not None:
            validate_block(data["baseline_pass"])
    except PredicateError as exc:
        raise ScenarioError(f"{where}: {exc}") from exc
    return Scenario(
        id=str(data["id"]), category=str(data["category"]),
        prompts={str(k): str(v) for k, v in prompts.items()},
        pass_block=data["pass"], baseline_pass=data.get("baseline_pass"),
        suites=tuple(data.get("suites") or ("m1",)), setup=dict(setup),
        timeout_s=int(data.get("timeout_s", 300)), arms=arms,
        target=data.get("target"), path=path,
    )


def load_scenarios(directory: Path, *, suite: str | None = None,
                   only: list[str] | None = None) -> list[Scenario]:
    if not directory.is_dir():
        raise ScenarioError(f"scenario directory not found: {directory}")
    out: list[Scenario] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.yaml")):
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if not isinstance(data, dict):
            raise ScenarioError(f"{path}: not a mapping")
        sc = parse_scenario(data, path)
        if sc.id in seen:
            raise ScenarioError(f"{path}: duplicate id {sc.id}")
        seen.add(sc.id)
        if suite and suite not in sc.suites:
            continue
        if only and sc.id not in only:
            continue
        out.append(sc)
    return out


def expand_cases(scenarios: list[Scenario], langs: list[str] | None = None) -> list[Case]:
    cases: list[Case] = []
    for sc in scenarios:
        for lang in ("en", "ru"):
            if lang in sc.prompts and (not langs or lang in langs):
                cases.append(Case(sc, lang))
    return cases
