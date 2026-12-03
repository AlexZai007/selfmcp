"""Definition hash: what changed about a tool, independent of key order (ARCH §16)."""

from __future__ import annotations

import hashlib
import json

from selfmcp_core.contracts import ToolDef


def def_hash(tool: ToolDef) -> str:
    doc = {"name": tool.name, "description": tool.description, "schema": tool.input_schema,
           "annotations": tool.annotations, "effect": tool.effect,
           "secret_slots": list(tool.secret_slots), "long_running": tool.long_running}
    if tool.sensitive_output:
        # Part of the definition (M3): raising or dropping the hint is a definition change.
        # Added only when set, so hashes of every other tool stay what they were.
        doc["sensitive_output"] = True
    raw = json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()
