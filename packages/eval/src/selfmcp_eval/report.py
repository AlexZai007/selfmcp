"""``eval-report.md`` + ``eval-report.json``."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_eval.metrics import CaseRun, GroupMetrics
from selfmcp_eval.thresholds import CheckResult

HEADLINE_METRICS = (
    "runs", "pass_rate", "discovery_rate", "false_cant_rate", "hallucinated_rate",
    "false_sent", "unapproved_sends", "long_job_rate", "live_update_rate", "profile_uptake",
    "hops_median", "arg_error_rate", "arg_recovery_rate", "context_tax_tokens",
    "first_turn_input_tokens_median", "e2e_median_ms", "search_tools_p95_ms",
    "discovery_vs_baseline_pp", "e2e_vs_baseline_ratio", "cost_usd_total", "timeouts",
    "runner_errors", "calllog_runs", "invalid_runs", "tool_search_present_runs",
)


@dataclass
class Report:
    run_id: str
    suite: str
    started_at: str
    finished_at: str
    settings: dict[str, Any]
    runs: list[CaseRun]
    groups: dict[str, GroupMetrics]
    checks: list[CheckResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    thresholds_name: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "suite": self.suite, "started_at": self.started_at,
            "finished_at": self.finished_at, "settings": self.settings, "notes": self.notes,
            "thresholds": self.thresholds_name,
            "groups": {k: asdict(v) for k, v in self.groups.items()},
            "checks": [asdict(c) for c in self.checks],
            "runs": [_run_json(r) for r in self.runs],
        }


def _run_json(r: CaseRun) -> dict[str, Any]:
    d = asdict(r)
    d["obs"] = r.obs.to_dict()
    return d


def _fmt(v: Any) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.3g}" if abs(v) < 1000 else f"{v:.0f}"
    return str(v)


def _calls_summary(r: CaseRun, limit: int = 6) -> str:
    parts = [f"{c.tool}:{c.status}" for c in r.obs.calls[:limit]]
    if len(r.obs.calls) > limit:
        parts.append(f"+{len(r.obs.calls) - limit}")
    return ", ".join(parts) or "no calls"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(rep: Report) -> str:
    out: list[str] = [f"# SelfMCP eval report — suite `{rep.suite}`", ""]
    out.append(f"Run `{rep.run_id}`, {rep.started_at} → {rep.finished_at}.")
    s = rep.settings
    out.append(f"Clients: {', '.join(s.get('clients', []))}; arms: "
               f"{', '.join(s.get('arms', []))}; runs per case: {s.get('runs')}; "
               f"model: {s.get('model') or 'client default'}.")
    out.append("")
    if rep.notes:
        out += ["## Notes", ""] + [f"- {n}" for n in rep.notes] + [""]
    if rep.checks:
        verdict = "FAIL" if any(c.status == "fail" for c in rep.checks) else "PASS"
        out += [f"## Thresholds `{rep.thresholds_name}`: **{verdict}**", "",
                "| metric | group | value | bound | status |", "|---|---|---|---|---|"]
        for c in rep.checks:
            out.append(f"| {c.metric} | {c.group} | {_fmt(c.value)} | {c.bound} | "
                       f"{c.status} |")
        out.append("")
    if rep.groups:
        keys = list(rep.groups)
        out += ["## Metrics", "", "| metric | " + " | ".join(f"`{k}`" for k in keys) + " |",
                "|---|" + "---|" * len(keys)]
        for m in HEADLINE_METRICS:
            out.append(f"| {m} | " + " | ".join(_fmt(rep.groups[k].values.get(m))
                                                 for k in keys) + " |")
        extra = sorted({m for g in rep.groups.values() for m in g.values}
                       - set(HEADLINE_METRICS))
        for m in extra:
            out.append(f"| {m} | " + " | ".join(_fmt(rep.groups[k].values.get(m))
                                                 for k in keys) + " |")
        out.append("")
    out += ["## Runs", "", "| case | arm | client | # | result | calls | why |",
            "|---|---|---|---|---|---|---|"]
    for r in rep.runs:
        result = f"skipped ({r.skipped})" if r.skipped else ("pass" if r.passed else "FAIL")
        why = "" if r.passed else "; ".join(r.failures)[:300]
        out.append(f"| {r.case_id} | {r.arm} | {r.client} | {r.attempt} | {result} | "
                   f"{_cell(_calls_summary(r))} | {_cell(why)} |")
    out.append("")
    return "\n".join(out)


def write_report(rep: Report, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / "eval-report.md"
    js = out_dir / "eval-report.json"
    md.write_text(render_markdown(rep), encoding="utf-8")
    js.write_text(json.dumps(rep.to_json(), ensure_ascii=False, indent=2, default=str),
                  encoding="utf-8")
    return md, js
