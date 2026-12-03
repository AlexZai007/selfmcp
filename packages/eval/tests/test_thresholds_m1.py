"""F4: A3 (discovery vs baseline) and A4 (live update, compact) can fail M1."""

from __future__ import annotations

from pathlib import Path

from selfmcp_eval.metrics import compute
from selfmcp_eval.thresholds import evaluate, load_thresholds

from .test_metrics_report import c, run

ROOT = Path(__file__).resolve().parents[3]
M1 = ROOT / "tests" / "eval" / "thresholds.m1.yaml"
ALPHA = ROOT / "tests" / "eval" / "thresholds.alpha.yaml"


def _check(metric: str) -> dict[str, object]:
    return next(ch for ch in load_thresholds(M1).checks if ch["metric"] == metric)


def test_a3_a4_are_required_in_m1() -> None:
    a3, a4 = _check("discovery_vs_baseline_pp"), _check("live_update_rate")
    assert a3.get("required") is True and a3["min"] == -10 and not a3.get("report_only")
    assert a4.get("required") is True and a4["min"] == 1.0 and a4["mode"] == "compact"
    assert not a4.get("report_only")


def test_alpha_file_unchanged_for_a3_a4() -> None:
    alpha = {ch["metric"]: ch for ch in load_thresholds(ALPHA).checks
             if ch["metric"] in ("discovery_vs_baseline_pp", "live_update_rate")}
    assert alpha["discovery_vs_baseline_pp"] == {"metric": "discovery_vs_baseline_pp",
                                                 "min": -3.0}
    assert alpha["live_update_rate"] == {"metric": "live_update_rate", "mode": "compact",
                                         "min": 1.0}


def _status(results: list, metric: str) -> set[str]:
    return {r.status for r in results if r.metric == metric}


def test_a3_fails_below_minus_10_pp_and_without_baseline() -> None:
    th = load_thresholds(M1)
    hub_bad = [run("discovery", False), run("discovery", True),
               run("discovery", True, "baseline"), run("discovery", True, "baseline")]
    assert _status(evaluate(th, compute(hub_bad), clients=["claude-code"]),
                   "discovery_vs_baseline_pp") == {"fail"}  # -50 pp
    hub_only = [run("discovery", True)]
    assert _status(evaluate(th, compute(hub_only), clients=["claude-code"]),
                   "discovery_vs_baseline_pp") == {"fail"}  # missing data, required
    ok = [run("discovery", True, calls=[c("media__veo_create")]),
          run("discovery", True, "baseline")]
    assert _status(evaluate(th, compute(ok), clients=["claude-code"]),
                   "discovery_vs_baseline_pp") == {"pass"}


def test_a4_fails_for_codex_compact_and_without_a_compact_group() -> None:
    th = load_thresholds(M1)
    miss = [run("live_update", False, client="codex", mode="compact"),
            run("live_update", True, client="codex", mode="compact")]
    assert _status(evaluate(th, compute(miss), clients=["codex"]),
                   "live_update_rate") == {"fail"}
    good = [run("live_update", True, client="codex", mode="compact")]
    assert _status(evaluate(th, compute(good), clients=["codex"]),
                   "live_update_rate") == {"pass"}
    # A run without any compact-mode client cannot skip A4: no data -> required -> fail.
    assert "client" not in _check("live_update_rate")
    assert _status(evaluate(th, compute([run("live_update", True)]), clients=["claude-code"]),
                   "live_update_rate") == {"fail"}
