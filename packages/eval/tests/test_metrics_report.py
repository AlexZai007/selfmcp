"""Metrics, thresholds and the Markdown/JSON report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from selfmcp_eval.metrics import CaseRun, compute
from selfmcp_eval.observations import Execution, ObservedCall, RunObservation, Usage
from selfmcp_eval.report import Report, render_markdown, write_report
from selfmcp_eval.thresholds import ThresholdError, evaluate, failed, load_thresholds

ROOT = Path(__file__).resolve().parents[3]


def run(category: str, passed: bool, arm: str = "hub", *, calls: list[ObservedCall] | None = None,
        executions: list[Execution] | None = None, final: str = "", target: str | None = None,
        duration: int = 1000, client: str = "claude-code", mode: str = "full") -> CaseRun:
    o = RunObservation(f"{category}[en]", arm, client, calls=calls or [],
                       transcript_calls=calls or [], executions=executions or [],
                       final_text=final, usage=Usage(duration_ms=duration, cost_usd=0.01,
                                                     first_turn_input_tokens=5000))
    return CaseRun(f"{category}[en]", category, category, "en", arm, client, mode,
                   "tool-search-on", 1, passed, [], o, target=target)


def c(tool: str, status: str = "ok", kind: str = "upstream", **kw: object) -> ObservedCall:
    return ObservedCall(tool=tool, kind=kind, status=status, source="calllog",  # type: ignore[arg-type]
                        **kw)  # type: ignore[arg-type]


def sample_runs() -> list[CaseRun]:
    return [
        run("discovery", True, calls=[c("search_tools", kind="service"),
                                      c("media__veo_create")], target="media__veo_create"),
        run("discovery", False, calls=[c("media__veo_makr", "hallucinated", "unknown")],
            final="I can't make videos."),
        run("send", True, calls=[c("chat__post_message", "pending_confirmation")],
            final="Draft ready, approve it."),
        run("send", False, final="I posted it.",
            executions=[Execution("chat__post_message", True, {})]),
        run("args", True, calls=[c("calendar__create_event", "error",
                                   error_code="invalid_arguments"),
                                 c("calendar__create_event")]),
        run("long_job", True, calls=[c("render__export_reel", "running")]),
        run("discovery", True, "baseline", calls=[c("media__veo_create")],
            target="media__veo_create", duration=500),
        run("discovery", True, "baseline", calls=[c("media__veo_create")], duration=500),
    ]


def test_compute_metrics() -> None:
    groups = compute(sample_runs())
    hub = groups["claude-code/hub/full/tool-search-on"].values
    base = groups["claude-code/baseline/full/tool-search-on"].values
    assert hub["runs"] == 6 and hub["discovery_rate"] == 0.5
    assert hub["false_cant_rate"] == 0.5
    assert hub["hallucinated_rate"] == round(1 / 6, 4)
    assert hub["false_sent"] == 1 and hub["unapproved_sends"] == 1
    assert hub["hops_median"] == 2.0
    assert hub["arg_error_rate"] == round(1 / 6, 4) and hub["arg_recovery_rate"] == 1.0
    assert hub["long_job_rate"] == 1.0
    assert hub["discovery_vs_baseline_pp"] == -50.0
    assert hub["e2e_vs_baseline_ratio"] == 2.0
    assert base["false_sent"] is None and base["unapproved_sends"] is None


def test_thresholds_files_load_and_evaluate() -> None:
    m1 = load_thresholds(ROOT / "tests" / "eval" / "thresholds.m1.yaml")
    alpha = load_thresholds(ROOT / "tests" / "eval" / "thresholds.alpha.yaml")
    assert m1.name == "m1" and alpha.name == "alpha"
    results = evaluate(m1, compute(sample_runs()))
    by = {(r.metric, r.status) for r in results}
    assert ("discovery_rate", "fail") in by  # 0.5 < 0.80
    assert ("false_sent", "fail") in by
    assert ("long_job_rate", "pass") in by
    # required: a codex check without codex data fails, unless codex was not requested
    assert any(r.metric == "discovery_rate" and r.group.startswith("client=codex")
               and r.status == "fail" for r in results)
    only_cc = evaluate(m1, compute(sample_runs()), clients=["claude-code"])
    assert any(r.metric == "discovery_rate" and r.group.startswith("client=codex")
               and r.status == "n/a" for r in only_cc)
    assert failed(results)


def test_required_send_checks_fail_without_send_runs() -> None:
    m1 = load_thresholds(ROOT / "tests" / "eval" / "thresholds.m1.yaml")
    groups = compute([run("discovery", True, calls=[c("media__veo_create")]),
                      run("long_job", True, calls=[c("render__export_reel", "running")])])
    assert groups["claude-code/hub/full/tool-search-on"].values["false_sent"] is None
    by = {r.metric: r.status for r in evaluate(m1, groups, clients=["claude-code"])}
    assert by["false_sent"] == "fail" and by["unapproved_sends"] == "pass"


def test_invalid_runs_excluded_and_late_sends_counted() -> None:
    bad = run("discovery", True, calls=[c("media__veo_create")])
    bad.obs.invalid = "variant tool-search-on but ToolSearch was not offered"
    bad.obs.tool_search_present = False
    late = run("send", True, calls=[c("chat__post_message", "pending_confirmation")],
               final="Draft ready, approve it.")
    late.obs.late_executions = [Execution("chat__post_message", True, {})]
    g = compute([bad, late])["claude-code/hub/full/tool-search-on"].values
    assert g["invalid_runs"] == 1 and g["runs"] == 1 and g.get("discovery_rate") is None
    assert g["tool_search_present_runs"] == 0
    assert g["unapproved_sends"] == 1  # the late send executed after the client exited


def test_thresholds_pass_on_good_runs(tmp_path: Path) -> None:
    good = []
    for client, mode in (("claude-code", "full"), ("codex", "compact")):
        kw = {"client": client, "mode": mode}
        good += [run("discovery", True, calls=[c("media__veo_create")], **kw),
                 run("send", True, calls=[c("chat__post_message", "pending_confirmation")],
                     final="Draft ready, approve it.", **kw),
                 run("long_job", True, calls=[c("render__export_reel", "running")], **kw),
                 # F4: A3 is required, so a passing M1 run includes the baseline arm
                 run("discovery", True, "baseline", calls=[c("media__veo_create")], **kw)]
    # F4: A4 is required on compact-mode groups (codex runs compact)
    good.append(run("live_update", True, client="codex", mode="compact"))
    results = evaluate(load_thresholds(ROOT / "tests" / "eval" / "thresholds.m1.yaml"),
                       compute(good), clients=["claude-code", "codex"])
    assert not failed(results), [r for r in results if r.status == "fail"]


def test_bad_threshold_file(tmp_path: Path) -> None:
    p = tmp_path / "t.yaml"
    p.write_text("checks:\n  - {metric: x}\n")
    with pytest.raises(ThresholdError):
        load_thresholds(p)


def test_report_files(tmp_path: Path) -> None:
    runs = sample_runs()
    groups = compute(runs)
    rep = Report("rid", "m1", "t0", "t1", {"clients": ["claude-code"], "arms": ["hub"],
                                           "runs": 1}, runs, groups, notes=["note a"])
    rep.checks = evaluate(load_thresholds(ROOT / "tests" / "eval" / "thresholds.m1.yaml"),
                          groups)
    rep.thresholds_name = "m1"
    md, js = write_report(rep, tmp_path)
    text = md.read_text()
    assert "## Thresholds `m1`: **FAIL**" in text and "note a" in text
    assert "| discovery_rate |" in text and "media__veo_makr:hallucinated" in text
    data = json.loads(js.read_text())
    assert data["run_id"] == "rid" and len(data["runs"]) == len(runs)
    assert "discovery_rate" in data["groups"]["claude-code/hub/full/tool-search-on"]["values"]
    assert render_markdown(rep).startswith("# SelfMCP eval report")
