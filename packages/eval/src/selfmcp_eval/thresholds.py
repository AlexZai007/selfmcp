"""Threshold files (``tests/eval/thresholds.*.yaml``) checked against group metrics.

```yaml
name: m1
checks:
  - {metric: discovery_rate, client: claude-code, min: 0.80}
  - {metric: hops_median, mode: compact, max: 2}
  - {metric: context_tax_tokens, report_only: true}
```
A check applies to hub-arm groups matching its optional ``client``/``mode``/``variant``
filters (``arm: baseline`` to target the baseline). A metric without data is ``missing``:
not a failure unless ``required: true``. A check whose ``client`` was not requested in this
run (``--client``) is ``n/a``; a requested client that was skipped has no data, so its
required checks fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from selfmcp_eval.metrics import GroupMetrics

_KEYS = {"metric", "client", "mode", "variant", "arm", "min", "max", "required",
         "report_only", "note"}


class ThresholdError(ValueError):
    pass


@dataclass
class CheckResult:
    metric: str
    group: str
    value: Any
    bound: str
    status: str  # pass|fail|missing|info
    note: str = ""


@dataclass
class Thresholds:
    name: str
    checks: list[dict[str, Any]]


def load_thresholds(path: Path) -> Thresholds:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise ThresholdError(f"{path}: needs a 'checks' list")
    for c in data["checks"]:
        if not isinstance(c, dict) or "metric" not in c:
            raise ThresholdError(f"{path}: every check needs 'metric'")
        unknown = set(c) - _KEYS
        if unknown:
            raise ThresholdError(f"{path}: unknown keys {sorted(unknown)} in {c}")
        if not c.get("report_only") and "min" not in c and "max" not in c:
            raise ThresholdError(f"{path}: check {c['metric']} needs min, max or report_only")
    return Thresholds(str(data.get("name", path.stem)), list(data["checks"]))


def _applies(check: dict[str, Any], g: GroupMetrics) -> bool:
    if g.arm != check.get("arm", "hub"):
        return False
    return all(check.get(k) in (None, getattr(g, k)) for k in ("client", "mode", "variant"))


def evaluate(th: Thresholds, groups: dict[str, GroupMetrics],
             clients: list[str] | None = None) -> list[CheckResult]:
    results: list[CheckResult] = []
    for check in th.checks:
        metric = str(check["metric"])
        bound = " ".join(f"{k} {check[k]}" for k in ("min", "max") if k in check)
        note = str(check.get("note", ""))
        if clients is not None and check.get("client") not in (None, *clients):
            results.append(CheckResult(metric, _filter_desc(check), None, bound, "n/a",
                                       "client not requested in this run"))
            continue
        matched = [g for g in groups.values() if _applies(check, g)]
        if not matched:
            results.append(CheckResult(metric, _filter_desc(check), None, bound,
                                       "fail" if check.get("required") else "missing", note))
            continue
        for g in matched:
            value = g.values.get(metric)
            if check.get("report_only"):
                status = "info"
            elif value is None:
                status = "fail" if check.get("required") else "missing"
            else:
                ok = ("min" not in check or value >= check["min"]) and (
                    "max" not in check or value <= check["max"])
                status = "pass" if ok else "fail"
            results.append(CheckResult(metric, g.group, value, bound or "-", status, note))
    return results


def _filter_desc(check: dict[str, Any]) -> str:
    parts = [f"{k}={check[k]}" for k in ("client", "arm", "mode", "variant") if k in check]
    return ",".join(parts) or "any"


def failed(results: list[CheckResult]) -> bool:
    return any(r.status == "fail" for r in results)
