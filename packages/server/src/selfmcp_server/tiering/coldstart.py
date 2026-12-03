"""Cold-start pins without service names in core (fix F6, ARCH §3.5, ADR 0020 #3).

Cold start = the built-in notes tools (``TieringSettings.cold_start``) plus connector
tools whose manifest says ``cold_start_pin: true``. A hint is honoured only for trust
``first_party``/``curated`` and at most ``MAX_PER_INSTANCE`` per instance; reserved
``__*`` tools never count. The hints come from the connector registry (WS-C3), which
reads them from approved manifests; tiering never names a tool of a connector.
"""

from __future__ import annotations

from collections.abc import Iterable

from selfmcp_core.contracts import CatalogEntry
from selfmcp_core.contracts.connectors import ColdStartHint, ColdStartHintSource, is_reserved_tool
from selfmcp_core.contracts.types import Trust

MAX_PER_INSTANCE = 2
HONOURED: frozenset[Trust] = frozenset({"first_party", "curated"})


def cold_start_names(builtin: Iterable[str], hints: Iterable[ColdStartHint],
                     entries: Iterable[CatalogEntry]) -> list[str]:
    """Ordered exposed names: built-ins first, then honoured hints in the given order."""
    by_native = {(e.upstream_id, e.name): e.exposed_name for e in entries}
    out = [n for n in builtin]
    per_instance: dict[str, int] = {}
    for h in hints:
        if h.trust not in HONOURED or is_reserved_tool(h.tool):
            continue
        name = by_native.get((h.upstream_id, h.tool))
        if name is None or name in out:
            continue
        if per_instance.get(h.upstream_id, 0) >= MAX_PER_INSTANCE:
            continue
        per_instance[h.upstream_id] = per_instance.get(h.upstream_id, 0) + 1
        out.append(name)
    return out


__all__ = ["HONOURED", "MAX_PER_INSTANCE", "ColdStartHint", "ColdStartHintSource",
           "cold_start_names"]
