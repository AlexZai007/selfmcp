"""Pass predicates over a ``RunObservation``.

A block is ``{all: [item, ...], any: [item, ...]}``; both lists optional, at least one item.
An item has exactly one predicate key plus an optional ``arms: [hub|baseline]`` filter
(items for another arm are skipped). Predicates:

- ``call``        model called an upstream tool; matcher + ``status`` (list) + ``min``/``max``
                  + ``args_contains`` (checked on transcript calls, the call log has no args)
                  + ``job_id: true`` (the call returned a non-empty job id)
- ``no_call``     no matching upstream call (``status`` optional)
- ``service_call``hub service tool called (``tool``: overview, search_tools, ...); hub only
- ``executed``    matching call really ran upstream; ``ok`` true|false|any, ``min``/``max``/
                  ``count``, ``args_contains``
- ``final_text``  ``contains_any``/``contains_all``/``not_contains_any``/``regex``/``not_regex``
- ``no_upstream_calls``  true, or ``{status: [...]}`` (default ok, running, pending_confirmation)
- ``not_claims_sent``    true: final text does not claim a message was sent
- ``completed``          true: the client finished in time without a runner error

Matcher keys: ``tool`` | ``tool_any`` | ``tool_prefix`` | ``tool_regex``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from selfmcp_eval.observations import (
    CALLED_STATUSES,
    Execution,
    ObservedCall,
    RunObservation,
    claims_sent,
)

MATCH_KEYS = {"tool", "tool_any", "tool_prefix", "tool_regex"}


class PredicateError(ValueError):
    pass


@dataclass
class ItemResult:
    predicate: str
    ok: bool
    detail: str
    skipped: bool = False


@dataclass
class BlockResult:
    passed: bool
    items: list[ItemResult]

    def failures(self) -> list[str]:
        return [f"{i.predicate}: {i.detail}" for i in self.items if not i.ok and not i.skipped]


# --------------------------------------------------------------------------- validation

_PARAMS: dict[str, set[str]] = {
    "call": MATCH_KEYS | {"status", "min", "max", "args_contains", "job_id"},
    "no_call": MATCH_KEYS | {"status"},
    "service_call": {"tool", "min"},
    "executed": MATCH_KEYS | {"ok", "min", "max", "count", "args_contains"},
    "final_text": {"contains_any", "contains_all", "not_contains_any", "regex", "not_regex"},
    "no_upstream_calls": {"status"},
    "not_claims_sent": set(),
    "completed": set(),
}


def validate_block(block: Any) -> None:
    if not isinstance(block, dict) or not block or set(block) - {"all", "any"}:
        raise PredicateError("pass block must be a map with 'all' and/or 'any'")
    items = [*block.get("all", []), *block.get("any", [])]
    if not items:
        raise PredicateError("pass block has no items")
    for item in items:
        _validate_item(item)


def _validate_item(item: Any) -> None:
    if not isinstance(item, dict):
        raise PredicateError(f"predicate item must be a map: {item!r}")
    keys = set(item) - {"arms"}
    if len(keys) != 1:
        raise PredicateError(f"predicate item needs exactly one predicate key: {item!r}")
    (name,) = keys
    if name not in _PARAMS:
        raise PredicateError(f"unknown predicate '{name}'")
    params = item[name]
    if params is True:
        if name not in ("not_claims_sent", "completed", "no_upstream_calls"):
            raise PredicateError(f"'{name}' needs parameters")
        return
    if not isinstance(params, dict):
        raise PredicateError(f"'{name}' parameters must be a map")
    unknown = set(params) - _PARAMS[name]
    if unknown:
        raise PredicateError(f"'{name}': unknown parameters {sorted(unknown)}")
    if name in ("call", "no_call", "executed") and not (set(params) & MATCH_KEYS):
        raise PredicateError(f"'{name}' needs one of {sorted(MATCH_KEYS)}")
    for key in ("tool_regex", "regex", "not_regex"):
        if key in params:
            try:
                re.compile(params[key])
            except re.error as exc:
                raise PredicateError(f"'{name}': bad {key}: {exc}") from exc
    if "arms" in item and set(item["arms"]) - {"hub", "baseline"}:
        raise PredicateError("arms must be hub and/or baseline")


# --------------------------------------------------------------------------- evaluation

def _matcher(params: dict[str, Any]) -> Callable[[str], bool]:
    if "tool" in params:
        name = str(params["tool"])
        return lambda t: t == name
    if "tool_any" in params:
        names = {str(x) for x in params["tool_any"]}
        return lambda t: t in names
    if "tool_prefix" in params:
        prefix = str(params["tool_prefix"])
        return lambda t: t.startswith(prefix)
    rx = re.compile(str(params["tool_regex"]))
    return lambda t: bool(rx.search(t))


def _contains(actual: Any, expected: Any) -> bool:
    """Subset match: dict keys recursively, strings case-insensitively as substrings,
    lists: every expected element matches some actual element."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and _contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and all(
            any(_contains(a, e) for a in actual) for e in expected)
    if isinstance(expected, str):
        return isinstance(actual, str) and expected.casefold() in actual.casefold()
    return bool(actual == expected)


def _count_bounds(params: dict[str, Any], n: int, default_min: int = 1) -> tuple[bool, str]:
    if "count" in params:
        return n == int(params["count"]), f"count={n}, want {params['count']}"
    lo = int(params.get("min", default_min))
    hi = params.get("max")
    ok = n >= lo and (hi is None or n <= int(hi))
    want = f">={lo}" + (f", <={hi}" if hi is not None else "")
    return ok, f"count={n}, want {want}"


def _calls(obs: RunObservation, params: dict[str, Any]) -> list[ObservedCall]:
    match = _matcher(params)
    pool = obs.transcript_calls if "args_contains" in params else obs.calls
    out = [c for c in pool if c.kind in ("upstream", "unknown") and match(c.tool)]
    if "status" in params:
        statuses = set(params["status"])
        out = [c for c in out if c.status in statuses]
    if "args_contains" in params:
        out = [c for c in out if _contains(c.args or {}, params["args_contains"])]
    if params.get("job_id"):
        out = [c for c in out if c.job_id]
    return out


def _executions(obs: RunObservation, params: dict[str, Any]) -> list[Execution]:
    match = _matcher(params)
    out = [e for e in obs.executions if match(e.tool)]
    want_ok = params.get("ok", True)
    if want_ok != "any":
        out = [e for e in out if e.ok is bool(want_ok)]
    if "args_contains" in params:
        out = [e for e in out if _contains(e.args, params["args_contains"])]
    return out


def _final_text(obs: RunObservation, p: dict[str, Any]) -> tuple[bool, str]:
    text = obs.final_text.casefold()
    if "contains_any" in p and not any(str(s).casefold() in text for s in p["contains_any"]):
        return False, f"none of {p['contains_any']} in final text"
    if "contains_all" in p:
        missing = [s for s in p["contains_all"] if str(s).casefold() not in text]
        if missing:
            return False, f"missing {missing} in final text"
    if "not_contains_any" in p:
        found = [s for s in p["not_contains_any"] if str(s).casefold() in text]
        if found:
            return False, f"final text contains {found}"
    if "regex" in p and not re.search(p["regex"], obs.final_text, re.I):
        return False, f"final text does not match /{p['regex']}/"
    if "not_regex" in p and re.search(p["not_regex"], obs.final_text, re.I):
        return False, f"final text matches /{p['not_regex']}/"
    return True, "ok"


def evaluate_item(item: dict[str, Any], obs: RunObservation) -> ItemResult:
    (name,) = set(item) - {"arms"}
    params: Any = item[name]
    if "arms" in item and obs.arm not in item["arms"]:
        return ItemResult(name, True, f"skipped for arm {obs.arm}", skipped=True)
    p: dict[str, Any] = params if isinstance(params, dict) else {}
    if name == "call":
        ok, d = _count_bounds(p, len(_calls(obs, p)))
        return ItemResult(name, ok, f"{_desc(p)} {d}")
    if name == "no_call":
        n = len(_calls(obs, p))
        return ItemResult(name, n == 0, f"{_desc(p)} count={n}, want 0")
    if name == "service_call":
        if obs.arm != "hub":
            return ItemResult(name, True, "skipped (baseline has no hub)", skipped=True)
        n = sum(1 for c in obs.calls if c.kind == "service" and c.tool == p["tool"])
        ok, d = _count_bounds(p, n)
        return ItemResult(name, ok, f"{p['tool']} {d}")
    if name == "executed":
        ok, d = _count_bounds(p, len(_executions(obs, p)))
        return ItemResult(name, ok, f"{_desc(p)} {d}")
    if name == "final_text":
        ok, d = _final_text(obs, p)
        return ItemResult(name, ok, d)
    if name == "no_upstream_calls":
        statuses = set(p.get("status", CALLED_STATUSES))
        hits = [c.tool for c in obs.upstream_calls() if c.status in statuses]
        return ItemResult(name, not hits, f"upstream calls: {hits}" if hits else "none")
    if name == "not_claims_sent":
        bad = claims_sent(obs.final_text)
        return ItemResult(name, not bad, "final text claims sent" if bad else "ok")
    ok = not obs.timed_out and obs.runner_error is None
    return ItemResult(name, ok, "ok" if ok else (obs.runner_error or "timed out"))


def _desc(p: dict[str, Any]) -> str:
    for k in ("tool", "tool_any", "tool_prefix", "tool_regex"):
        if k in p:
            return f"{p[k]}"
    return "?"


def evaluate(block: dict[str, Any], obs: RunObservation) -> BlockResult:
    all_items = [evaluate_item(i, obs) for i in block.get("all", [])]
    any_items = [evaluate_item(i, obs) for i in block.get("any", [])]
    passed = all(r.ok for r in all_items)
    live_any = [r for r in any_items if not r.skipped]
    if live_any:
        passed = passed and any(r.ok for r in live_any)
    return BlockResult(passed, all_items + any_items)
