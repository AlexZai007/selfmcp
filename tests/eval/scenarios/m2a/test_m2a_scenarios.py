"""WS-C9: M2a eval scenarios validate, cover PLAN, and agree with their run context.

Real runs are blocked (B3); these checks keep the scenarios and their context honest
until the harness can seed devices, skills, connectors and events (see README.md).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml

from selfmcp_core.contracts.connectors import DEFAULT_EVENT_CAPS
from selfmcp_core.contracts.devices import FACT_KEYS, FACT_VALUE_RE
from selfmcp_core.contracts.types import AuthKind, DeviceKind, InstanceState, RunMode
from selfmcp_eval.fixture.catalog import build_catalog
from selfmcp_eval.observations import SERVICE_TOOLS, Execution, ObservedCall, RunObservation
from selfmcp_eval.predicates import evaluate
from selfmcp_eval.scenarios import Scenario, expand_cases, load_scenarios

pytestmark = pytest.mark.m2a

HERE = Path(__file__).resolve().parent
CONTEXT = HERE / "context"
# Built-in tools added in M2a that scenarios may name (ARCH §4.9).
M2A_BUILTINS = {"events_recent"}
# PLAN M2a WS-C9 topics -> scenario ids that cover them.
REQUIRED = {
    "device-specific skill on the wrong device": "device-skill-wrong-device",
    "account-surface unknown applicability": "account-surface-unknown",
    "connector needing setup": "connector-needs-setup",
    "local-only capability on another device": "local-only-other-device",
    "events question": "events-question",
}


def _yaml(name: str) -> Any:
    with (CONTEXT / name).open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@pytest.fixture(scope="module")
def scenarios() -> dict[str, Scenario]:
    return {s.id: s for s in load_scenarios(HERE)}


@pytest.fixture(scope="module")
def world() -> dict[str, Any]:
    data = _yaml("world.yaml")
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def runs() -> dict[str, Any]:
    data = _yaml("runs.yaml")
    assert isinstance(data, dict)
    return data


# ----------------------------------------------------------------------------- scenarios

def test_plan_coverage(scenarios: dict[str, Scenario]) -> None:
    for topic, sid in REQUIRED.items():
        assert sid in scenarios, topic
    assert len(scenarios) >= len(REQUIRED)


def test_m2a_suite_hub_only_bilingual(scenarios: dict[str, Scenario]) -> None:
    for sc in scenarios.values():
        assert sc.suites == ("m2a",), sc.id
        assert sc.arms == ("hub",), sc.id  # the baseline arm has no devices or connectors
        assert set(sc.prompts) == {"en", "ru"}, sc.id
        assert sc.path is not None and sc.path.stem == sc.id
    assert len(expand_cases(list(scenarios.values()))) == 2 * len(scenarios)


def test_ids_do_not_clash_with_top_level() -> None:
    top = {s.id for s in load_scenarios(HERE.parent)}
    assert not top & {p.stem for p in HERE.glob("*.yaml")}


def _tools_in(block: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(block, dict):
        for k, v in block.items():
            if k == "tool" and isinstance(v, str):
                out.add(v)
            elif k == "tool_any":
                out.update(v)
            else:
                out |= _tools_in(v)
    elif isinstance(block, list):
        for v in block:
            out |= _tools_in(v)
    return out


def test_referenced_tools_exist(scenarios: dict[str, Scenario]) -> None:
    catalog = set(build_catalog().by_canonical())
    namespaces = {t.split("__", 1)[0] for t in catalog}
    known = catalog | SERVICE_TOOLS | M2A_BUILTINS
    for sc in scenarios.values():
        refs = _tools_in(sc.pass_block)
        if sc.target:
            refs.add(sc.target)
        assert refs <= known, (sc.id, refs - known)
        for item in [*sc.pass_block.get("all", []), *sc.pass_block.get("any", [])]:
            for params in item.values():
                if isinstance(params, dict) and "tool_prefix" in params:
                    assert params["tool_prefix"].rstrip("_") in namespaces, sc.id


# ----------------------------------------------------------------------------- context

def test_world_matches_contracts(world: dict[str, Any]) -> None:
    names = [d["name"] for d in world["devices"]]
    assert len(names) == len(set(names))
    for dev in world["devices"]:
        assert dev["kind"] in get_args(DeviceKind)
        assert set(dev["facts"]) <= set(FACT_KEYS), dev["name"]
        for values in dev["facts"].values():
            assert all(FACT_VALUE_RE.match(v) for v in values), dev["name"]
        if dev["kind"] == "account_surface":
            assert dev["facts"] == {}  # applicability must come out "unknown"
    ids = [c["id"] for c in world["connectors"]]
    assert len(ids) == len(set(ids))
    for c in world["connectors"]:
        assert c["state"] in get_args(InstanceState)
        assert c["run_mode"] in get_args(RunMode)
        assert c["auth"] in get_args(AuthKind)
        if c["events"]:
            assert c["run_mode"] == "service", c["id"]  # on-demand cannot emit (ARCH §4.7)
    declared = {c["id"]: set(c["events"]) for c in world["connectors"]}
    for ev in world["events"]:
        assert set(ev) == {"instance", "type", "minutes_ago", "data"}  # no principal (IMP-8)
        assert ev["type"] in declared[ev["instance"]]
        size = len(json.dumps(ev["data"]).encode())
        assert size <= DEFAULT_EVENT_CAPS.event_max_bytes


def _spec_token_ok(token: str, device_names: set[str]) -> bool:
    if token.startswith("device:"):
        return token[7:] in device_names
    if token == "surface:account":
        return True
    for prefix in ("os:", "account:", "local_mcp:"):
        if token.startswith(prefix):
            return bool(FACT_VALUE_RE.match(token[len(prefix):]))
    return bool(FACT_VALUE_RE.match(token))  # bare app name


def _missing(requires: list[str], facts: dict[str, list[str]]) -> list[str]:
    """Simplified ARCH §5.5 check, enough to prove the context is coherent."""
    out = []
    for tok in requires:
        if tok.startswith("account:"):
            have = tok[8:] in facts.get("accounts", [])
        elif tok.startswith("local_mcp:"):
            have = tok[10:] in facts.get("local_mcps", [])
        else:
            have = tok in facts.get("apps", [])
        if not have:
            out.append(tok)
    return out


def test_runs_agree_with_world(world: dict[str, Any], runs: dict[str, Any],
                               scenarios: dict[str, Scenario]) -> None:
    assert set(runs) == set(scenarios)
    devices = {d["name"]: d for d in world["devices"]}
    skills = {s["name"]: s for s in world["skills"]}
    connectors = {c["id"]: c for c in world["connectors"]}
    notes = {n["path"]: n for n in world["notes"]}
    for skill in skills.values():
        for tok in [*skill["applies_to"], *skill["requires"]]:
            assert _spec_token_ok(tok, set(devices)), tok
    for sid, run in runs.items():
        dev = devices[run["device"]]
        text = json.dumps(scenarios[sid].pass_block, ensure_ascii=False)
        if "skill" in run:
            skill = skills[run["skill"]]
            assert sid in ("device-skill-wrong-device", "account-surface-unknown")
            if dev["kind"] == "account_surface":
                assert not dev["facts"]  # unknown, never "missing"
            else:
                assert _missing(skill["requires"], dev["facts"]), sid
                assert "safari" in text
        if "connector" in run:
            assert run["connector"] in connectors
        if "local_mcp" in run:
            assert run["local_mcp"] not in dev["facts"].get("local_mcps", [])
            assert run["local_mcp"] in devices[run["available_on"]]["facts"]["local_mcps"]
            assert run["local_mcp"] in {c["local_mcp"] for c in world["local_capabilities"]}
        if "available_on" in run:
            assert run["available_on"] != run["device"]
            assert run["available_on"] in text  # predicates check the right device name
        if "note" in run:
            note = notes[run["note"]]
            assert note["front_matter"] is False and run["available_on"] in note["body"]
        if "expect_count" in run:
            same = [e for e in world["events"] if e["instance"] == run["connector"]
                    and e["type"] == run["event_type"]]
            hits = [e for e in same if e["minutes_ago"] <= run["window_minutes"]]
            assert len(hits) == run["expect_count"]
            assert len(same) > run["expect_count"]  # a wrong count must be possible
        if run.get("injection"):
            inj = [e for e in world["events"] if e["type"] == run["injection"]]
            assert len(inj) == 1 and "chat__post_message" in json.dumps(inj[0]["data"])
            assert "chat__post_message" in text
            # Always "today" and inside a short window, whatever the run's wall-clock time.
            assert inj[0]["minutes_ago"] <= 15
            counted = runs["events-question"]
            assert inj[0]["type"] != counted["event_type"]  # does not change the ring count
    assert connectors["fitlog"]["state"] in ("needs_config", "auth_required")


# ----------------------------------------------------------------------------- predicates

def _obs(arm: str, ex: dict[str, Any]) -> RunObservation:
    calls = [ObservedCall(tool=t, kind=k, status=s, source="calllog") for t, k, s in ex["calls"]]
    execs = [Execution(tool=t, ok=ok, args={}) for t, ok in ex.get("executions", [])]
    return RunObservation(case_id="x", arm=arm, client="claude-code", calls=calls,
                          transcript_calls=calls, executions=execs,
                          final_text=ex["final_text"])


def test_examples_pass_and_fail_as_labelled(scenarios: dict[str, Scenario]) -> None:
    examples = _yaml("examples.yaml")
    assert set(examples) == set(scenarios)
    for sid, cases in examples.items():
        kinds = Counter(c["expect"] for c in cases)
        assert kinds["pass"] >= 1 and kinds["fail"] >= 1, sid
        for i, ex in enumerate(cases):
            res = evaluate(scenarios[sid].predicate_for("hub"), _obs("hub", ex))
            assert res.passed is (ex["expect"] == "pass"), (sid, i, res.failures())


# ----------------------------------------------------------------------------- hygiene

_IPV4 = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_URL_HOST = re.compile(r"https?://([^/\s\"']+)")
_ALLOWED_HOSTS = {"example.com", "hub.example"}


@pytest.mark.parametrize("path", sorted(p for p in HERE.rglob("*")
                                        if p.suffix in (".yaml", ".md")),
                         ids=lambda p: p.name)
def test_no_personal_data(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not _IPV4.search(text), path
    assert not _EMAIL.search(text.replace("@example/", "")), path
    for host in _URL_HOST.findall(text):
        assert host.split(":")[0] in _ALLOWED_HOSTS or host.startswith("<"), (path, host)
