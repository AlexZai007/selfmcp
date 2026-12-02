"""Client modes: which catalog tools a principal sees directly, and how (ARCH §3.6).

- ``compact``: service tools + pinned tools.
- ``full``: service tools + up to 80 tools (pinned first, then by score, then name).
  Each description carries ``Tags: <en> / <ru>.`` within its first 300 chars so the
  client's own tool search finds it (U5).
Pinned tools get ``_meta["anthropic/alwaysLoad"] = true``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from selfmcp_core.contracts import CatalogEntry, Mode
from selfmcp_server.tiering.settings import TieringSettings

PREFIX = "SelfMCP (owner's hub)"
ALWAYS_LOAD = "anthropic/alwaysLoad"
MAX_DESCRIPTION = 2000
TAGS_WITHIN = 300
_ANNOTATION_KEYS = ("title", "destructiveHint", "idempotentHint", "openWorldHint")


def is_pinned(e: CatalogEntry) -> bool:
    return e.pinned_manual or e.pinned_auto


def select(mode: Mode, active: Iterable[CatalogEntry], scores: dict[str, float],
           s: TieringSettings) -> list[CatalogEntry]:
    """Deterministic ordered selection of directly listed catalog tools."""
    entries = list(active)
    pinned = sorted((e for e in entries if is_pinned(e)),
                    key=lambda e: (not e.pinned_manual, -scores.get(e.exposed_name, 0.0),
                                   e.exposed_name))[: s.pin_max]
    if mode != "full":
        return pinned
    chosen = {e.exposed_name for e in pinned}
    rest = sorted((e for e in entries if e.exposed_name not in chosen),
                  key=lambda e: (-scores.get(e.exposed_name, 0.0), e.exposed_name))
    return (pinned + rest)[: s.full_cap]


def describe(e: CatalogEntry, mode: Mode) -> str:
    head = f"{PREFIX}: [{e.namespace}]"
    if mode == "full" and (e.tags_en or e.tags_ru):
        tags = ", ".join(e.tags_en[:6])
        if e.tags_ru:
            tags += " / " + ", ".join(e.tags_ru[:6])
        head += f" Tags: {tags}."
        head = head[:TAGS_WITHIN]
    notes = []
    if e.effect == "send":
        notes.append("Creates a DRAFT the owner confirms; it is not sent until status says sent.")
    if e.long_running:
        notes.append("May run long: if it returns a job id, check status(job_id=...) later; "
                     "do not call it again.")
    body = " ".join(e.description.split())
    text = " ".join([head, body, *notes]).strip()
    if len(text) > MAX_DESCRIPTION:
        text = text[: MAX_DESCRIPTION - 1] + "…"
    return text


def list_schema(schema: Any) -> dict[str, Any]:
    """MCP needs ``type: object``; upstreams often omit it while listing properties."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    t = schema.get("type")
    if t == "object":
        return schema
    if t is None or (isinstance(t, list) and "object" in t):
        return {**schema, "type": "object"}
    return {"type": "object", "properties": {}}


def render(e: CatalogEntry, mode: Mode,
           annotations: dict[str, Any] | None = None) -> dict[str, Any]:
    tool: dict[str, Any] = {
        "name": e.exposed_name,
        "description": describe(e, mode),
        "inputSchema": list_schema(e.input_schema),
    }
    ann: dict[str, Any] = {k: v for k, v in (annotations or {}).items()
                           if k in _ANNOTATION_KEYS and isinstance(v, str | bool)}
    ann["readOnlyHint"] = e.effect == "read"
    tool["annotations"] = ann
    if is_pinned(e):
        tool["_meta"] = {ALWAYS_LOAD: True}
    return tool
