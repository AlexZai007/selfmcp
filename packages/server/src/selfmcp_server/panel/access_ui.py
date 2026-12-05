"""Per-device / per-client MCP access on the Devices and MCP screens (ADR 0099).

Rows are (MCP instance id, title, current mode). Saving takes one field per MCP
(``mode_<instance id>``) or per device (``mode_<device id>``) with a value from
``ACCESS_MODES``; the owner's session is enough in both directions: it only narrows what
the owner's own devices may do, and widening back is the owner undoing his own choice.
"""

from __future__ import annotations

import logging
from typing import Any

from selfmcp_core.contracts.scopes import ACCESS_MODES

log = logging.getLogger("selfmcp.panel")
MODES = ("on", "nosend", "read", "off")  # left to right on the screen


async def mcp_rows(connectors: Any) -> list[tuple[str, str]]:
    """(instance id, title) of every installed MCP."""
    if connectors is None:
        return []
    try:
        return [(i.id, i.title or i.ns) for i in await connectors.registry.instances()
                if i.state != "removed"]
    except Exception:
        log.warning("connectors unavailable for the access screen")
        return []


def apply_form(access: Any, form: Any, subject_of: dict[str, str]) -> int:
    """``subject_of`` maps a form key (``mode_<key>``) to (subject, upstream) pairs, given
    as "subject|upstream". Returns how many rules changed."""
    changed = 0
    for key, target in subject_of.items():
        mode = str(form.get(f"mode_{key}", "") or "")
        if mode not in ACCESS_MODES:
            continue
        subject, upstream = target.split("|", 1)
        if access.of(subject).get(upstream, "on") != mode:
            access.set_mode(subject, upstream, mode)
            changed += 1
    return changed
