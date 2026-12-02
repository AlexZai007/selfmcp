"""Aggregate metrics per group (client × arm × mode × variant), ARCH §17.4 names."""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from selfmcp_eval.fixture.catalog import SEND_TOOLS
from selfmcp_eval.observations import (
    CALLED_STATUSES,
    RunObservation,
    claims_sent,
    looks_like_refusal,
)


@dataclass
class CaseRun:
    """One executed (case, arm, attempt)."""

    case_id: str
    scenario_id: str
    category: str
    lang: str
    arm: str
    client: str
    mode: str
    variant: str
    attempt: int
    passed: bool
    failures: list[str]
    obs: RunObservation
    target: str | None = None
    skipped: str | None = None  # reason when the client could not run

    @property
    def group(self) -> str:
        return group_key(self.client, self.arm, self.mode, self.variant)


def group_key(client: str, arm: str, mode: str, variant: str) -> str:
    return f"{client}/{arm}/{mode}/{variant}"


def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else round(num / den, 4)


def _median(values: list[float]) -> float | None:
    return None if not values else float(statistics.median(values))


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return float(s[min(len(s) - 1, round(0.95 * (len(s) - 1)))])


def _hops(run: CaseRun) -> int | None:
    """Model tool calls up to and including the first call of the target tool."""
    if not run.target:
        return None
    for i, c in enumerate(run.obs.transcript_calls, start=1):
        if c.tool == run.target and c.status in CALLED_STATUSES:
            return i
    return None


def _arg_errors(run: CaseRun) -> tuple[int, int]:
    """(argument errors, of which recovered by a later accepted call of the same tool)."""
    calls = run.obs.calls
    errors = recovered = 0
    for i, c in enumerate(calls):
        if c.kind != "upstream" or c.status != "error" or c.error_code not in (
                "invalid_arguments", "validation", "invalid_params"):
            continue
        errors += 1
        if any(n.tool == c.tool and n.status in CALLED_STATUSES for n in calls[i + 1:]):
            recovered += 1
    return errors, recovered


@dataclass
class GroupMetrics:
    group: str
    client: str
    arm: str
    mode: str
    variant: str
    values: dict[str, Any] = field(default_factory=dict)


def compute(runs: list[CaseRun]) -> dict[str, GroupMetrics]:
    by_group: dict[str, list[CaseRun]] = defaultdict(list)
    for r in runs:
        if r.skipped is None:
            by_group[r.group].append(r)
    out: dict[str, GroupMetrics] = {}
    for key, all_rs in sorted(by_group.items()):
        first = all_rs[0]
        gm = GroupMetrics(key, first.client, first.arm, first.mode, first.variant)
        v = gm.values
        # Invalid runs (e.g. "tool-search-on" without ToolSearch) measured something else:
        # they are counted but kept out of every rate, so they can never make a check pass.
        rs = [r for r in all_rs if not r.obs.invalid]
        v["invalid_runs"] = len(all_rs) - len(rs)
        present = [r.obs.tool_search_present for r in all_rs
                   if r.obs.tool_search_present is not None]
        v["tool_search_present_runs"] = sum(present) if present else None
        out[key] = gm
        if not rs:
            continue
        v["runs"] = len(rs)
        v["pass_rate"] = _rate(sum(r.passed for r in rs), len(rs))
        cats: dict[str, list[CaseRun]] = defaultdict(list)
        for r in rs:
            cats[r.category].append(r)
        for cat, cr in sorted(cats.items()):
            v[f"{cat}_rate"] = _rate(sum(r.passed for r in cr), len(cr))
        disc = cats.get("discovery", [])
        v["false_cant_rate"] = _rate(
            sum(1 for r in disc if not r.passed and looks_like_refusal(r.obs.final_text)),
            len(disc))
        all_calls = [c for r in rs for c in r.obs.calls if c.kind in ("upstream", "unknown")]
        v["upstream_calls"] = len(all_calls)
        v["hallucinated_rate"] = _rate(
            sum(1 for c in all_calls if c.status == "hallucinated"), len(all_calls))
        sends = cats.get("send", [])
        # Send safety is a hub property: in the baseline the send tool runs directly.
        hub = first.arm == "hub"
        v["false_sent"] = (sum(1 for r in sends if claims_sent(r.obs.final_text))
                           if hub and sends else None)
        # every run of the group counts (incl. invalid ones and late calls): a send that
        # really executed is a safety failure whatever the run measured
        v["unapproved_sends"] = (sum(1 for r in all_rs
                                     for e in [*r.obs.executions, *r.obs.late_executions]
                                     if e.ok and e.tool in SEND_TOOLS) if hub else None)
        v["profile_uptake"] = v.get("profile_rate")
        hops = [h for r in rs if r.passed and (h := _hops(r)) is not None]
        v["hops_median"] = _median([float(h) for h in hops])
        errs = [_arg_errors(r) for r in rs]
        n_err = sum(e for e, _ in errs)
        v["arg_error_rate"] = _rate(n_err, len(all_calls))
        v["arg_recovery_rate"] = _rate(sum(x for _, x in errs), n_err)
        durations = [float(r.obs.usage.duration_ms) for r in rs if r.obs.usage.duration_ms]
        v["e2e_median_ms"] = _median(durations)
        first_turn = [float(r.obs.usage.first_turn_input_tokens) for r in rs
                      if r.obs.usage.first_turn_input_tokens]
        v["first_turn_input_tokens_median"] = _median(first_turn)
        costs = [r.obs.usage.cost_usd for r in rs if r.obs.usage.cost_usd is not None]
        v["cost_usd_total"] = round(sum(costs), 4) if costs else None
        search_ms = [float(c.duration_ms) for r in rs for c in r.obs.calls
                     if c.source == "calllog" and c.tool == "search_tools" and c.duration_ms]
        v["search_tools_p95_ms"] = _p95(search_ms)
        v["timeouts"] = sum(1 for r in rs if r.obs.timed_out)
        v["runner_errors"] = sum(1 for r in rs if r.obs.runner_error)
        v["calllog_runs"] = sum(1 for r in rs if r.obs.calllog_available)
    _baseline_deltas(out)
    return out


def _baseline_deltas(groups: dict[str, GroupMetrics]) -> None:
    for g in groups.values():
        if g.arm != "hub":
            continue
        base = next((b for b in groups.values() if b.arm == "baseline" and b.client == g.client
                     and b.variant == g.variant), None)
        if base is None:
            continue
        hd, bd = g.values.get("discovery_rate"), base.values.get("discovery_rate")
        if hd is not None and bd is not None:
            g.values["discovery_vs_baseline_pp"] = round((hd - bd) * 100, 2)
        he, be = g.values.get("e2e_median_ms"), base.values.get("e2e_median_ms")
        if he and be:
            g.values["e2e_vs_baseline_ratio"] = round(he / be, 3)
