"""Forgiving ``call_tool`` (ARCH §3.3, U10).

- ``arguments`` as a JSON string -> parsed; missing ``arguments`` -> other top-level keys
  hoisted into it; common aliases (``tool``, ``args``, ``params``, ...) accepted.
- Name resolution through ``CatalogStore.resolve``: exact -> native -> suffix -> fuzzy.
- Light type coercion ("5" -> 5 for integer params, "true" -> true, JSON text for
  object/array params), then JSON Schema 2020-12 validation. Failures are tool results
  with ``isError: true`` whose first line says what to change - never JSON-RPC errors.
Every applied fix is reported by kind (counted per client family in analytics).
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import jsonschema
from jsonschema.exceptions import SchemaError

from selfmcp_core.contracts import CatalogEntry, Resolution, ToolResult
from selfmcp_server.catalog.search import schema_inline

log = logging.getLogger(__name__)

NAME_KEYS = ("name", "tool", "tool_name", "toolName")
ARG_KEYS = ("arguments", "args", "params", "parameters", "input", "tool_input")
SCHEMA_IN_ERROR = 3000


@dataclass
class ParsedCall:
    name: str | None
    arguments: dict[str, Any]
    fixes: list[str] = field(default_factory=list)
    error: str | None = None


def parse_call_tool(raw: dict[str, Any]) -> ParsedCall:
    """Split the ``call_tool`` service-tool input into (name, arguments)."""
    raw = dict(raw or {})
    fixes: list[str] = []
    name = None
    for k in NAME_KEYS:
        if isinstance(raw.get(k), str) and raw[k].strip():
            name = raw.pop(k).strip()
            if k != "name":
                fixes.append("name_alias")
            break
    for k in NAME_KEYS:
        raw.pop(k, None)
    args: Any = None
    found = False
    for k in ARG_KEYS:
        if k in raw:
            args = raw.pop(k)
            found = True
            if k != "arguments":
                fixes.append("arguments_alias")
            break
    if not found:
        args = dict(raw)
        if raw:
            fixes.append("hoisted_arguments")
    elif raw and isinstance(args, dict):  # extra top-level keys next to arguments
        args = {**raw, **args}
        fixes.append("hoisted_arguments")
    if isinstance(args, str):
        text = args.strip()
        try:
            args = json.loads(text) if text else {}
            fixes.append("arguments_string")
        except json.JSONDecodeError:
            return ParsedCall(name, {}, fixes, "arguments must be a JSON object, e.g. "
                              "{\"name\": \"<tool>\", \"arguments\": {\"key\": \"value\"}}; "
                              "the string given is not valid JSON.")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return ParsedCall(name, {}, fixes, "arguments must be a JSON object (key -> value), "
                          f"got {type(args).__name__}.")
    return ParsedCall(name, args, fixes)


_INT_RE = re.compile(r"-?[0-9]+")
_NUM_RE = re.compile(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")


def _coerce(value: Any, schema: dict[str, Any]) -> tuple[Any, bool]:
    """Fix an obviously mistyped string; anything doubtful is left for validation."""
    t = schema.get("type")
    types = set(t) if isinstance(t, list) else {t}
    if not isinstance(value, str) or "string" in types:
        return value, False  # already valid as a string ("007" stays "007")
    v = value.strip()
    if "integer" in types and _INT_RE.fullmatch(v):
        return int(v), True
    if "number" in types and _NUM_RE.fullmatch(v):
        try:
            num = float(v) if any(c in v for c in ".eE") else int(v)
        except (ValueError, OverflowError):
            return value, False
        if isinstance(num, float) and not math.isfinite(num):
            return value, False
        return num, True
    if "boolean" in types and v.lower() in ("true", "false"):
        return v.lower() == "true", True
    if types & {"object", "array"} and v[:1] in "{[":
        try:
            parsed = json.loads(v)
        except (json.JSONDecodeError, RecursionError):
            return value, False
        return parsed, True
    return value, False


def coerce_args(args: dict[str, Any], schema: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    fixes: list[str] = []
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return args, fixes
    # {"arguments": {...}} nested once more, when the tool has no such parameter
    if set(args) == {"arguments"} and "arguments" not in props and isinstance(
            args["arguments"], dict | str):
        inner: Any = args["arguments"]
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except json.JSONDecodeError:
                inner = None
        if isinstance(inner, dict):
            args = inner
            fixes.append("unwrapped_arguments")
    out = dict(args)
    changed = False
    for key, value in args.items():
        sub = props.get(key)
        if isinstance(sub, dict):
            out[key], did = _coerce(value, sub)
            changed = changed or did
    if changed:
        fixes.append("coerced_types")
    return out, fixes


def _mask_secrets(value: Any) -> Any:
    """``{"$secret": ref}`` validates as a string; the gateway decides if the slot allows it."""
    if isinstance(value, dict):
        if set(value) == {"$secret"} and isinstance(value["$secret"], str):
            return "<secret>"
        return {k: _mask_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_secrets(v) for v in value]
    return value


def validation_error(entry: CatalogEntry, args: dict[str, Any]) -> str | None:
    schema = entry.input_schema if isinstance(entry.input_schema, dict) else {}
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        errors = sorted(validator.iter_errors(_mask_secrets(args)),
                        key=lambda e: (len(e.path), e.message))
    except SchemaError:
        return None  # upstream schema is broken; let the upstream judge the call
    except Exception:  # unknown types, unresolvable $refs: same, never block on our side
        log.warning("schema validation skipped", extra={"fields": {"tool": entry.exposed_name}})
        return None
    if not errors:
        return None
    err = errors[0]
    where = "/".join(str(p) for p in err.absolute_path) or "arguments"
    return f"{where}: {err.message}"


def invalid_args_result(entry: CatalogEntry, problem: str) -> ToolResult:
    schema = json.dumps(entry.input_schema, ensure_ascii=False, sort_keys=True)
    if len(schema) > SCHEMA_IN_ERROR:
        schema = schema[:SCHEMA_IN_ERROR] + "…"
    text = (f"Invalid arguments for {entry.exposed_name} - change {problem} and call again.\n"
            f"Expected: {schema_inline(entry.input_schema)}\nSchema: {schema}")
    return ToolResult.text(text, is_error=True, structured={
        "error": "invalid_arguments", "tool": entry.exposed_name, "problem": problem,
        "schema": entry.input_schema})


def unknown_tool_result(raw_name: str, resolution: Resolution) -> ToolResult:
    cands = resolution.candidates[:3]
    if cands:
        lines = [f"- {c.exposed_name}: {schema_inline(c.input_schema)}" for c in cands]
        text = (f"Unknown tool \"{raw_name}\". Closest tools:\n" + "\n".join(lines) +
                "\nCall one of them (directly or via call_tool), or search_tools with other "
                "words.")
    else:
        text = (f"Unknown tool \"{raw_name}\". Call search_tools with what you want to do "
                "(any language) to find the right tool.")
    return ToolResult.text(text, is_error=True, structured={
        "error": "unknown_tool", "name": raw_name,
        "candidates": [{"name": c.exposed_name, "schema_inline": schema_inline(c.input_schema)}
                       for c in cands]})


def only_visible(resolution: Resolution,
                 keep: Callable[[CatalogEntry], bool]) -> Resolution:
    """Drop candidates the caller may not call, so hints never name hidden tools (F1)."""
    return replace(resolution, candidates=[c for c in resolution.candidates if keep(c)])


def fix_kind_for(resolution: Resolution) -> list[str]:
    return [] if resolution.how in ("exact", "none") else [f"name_{resolution.how}"]
