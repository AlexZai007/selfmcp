"""``get_skill`` applicability stub (ARCH §5.5, §9). Skills land with the profile module
(M4); until then the MCP front can call ``render_skill`` with whatever it has.

The applicability line comes first, so a model on the wrong device reads it before the
steps. A skill set to "hide when not applicable" is left out of lists for that device
(``listed``), but stays readable by name: hiding never depends on facts alone for reads.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from selfmcp_core.contracts.devices import AppliesSpec, DeviceView
from selfmcp_server.devices.applies import Applicability, flag, skill_preamble


def render_skill(name: str, trigger: str, body: str | None, spec: AppliesSpec,
                 device: DeviceView | None,
                 checker: Applicability | None = None) -> tuple[str, dict[str, Any]]:
    """Text + structured content of a ``get_skill`` result for the calling device."""
    checker = checker or Applicability()
    pre = skill_preamble(spec, device, checker)
    head = f"Skill {name}: {trigger}"
    text = "\n".join(x for x in (pre, head, body or "") if x)
    return text, {"name": name, "trigger": trigger, "instructions": body,
                  **flag(spec, device, checker)}


def listed(spec: AppliesSpec, device: DeviceView | None, *, hide_when_not_applicable: bool,
           checker: Applicability | None = None) -> bool:
    """Whether a skill appears in ``overview``/prompt lists for this device. Only a
    definite ``does_not_apply`` hides, and only when the owner opted the skill in."""
    if not hide_when_not_applicable:
        return True
    return (checker or Applicability()).applies(spec, device).status != "does_not_apply"


def hide_flag(meta: Mapping[str, Any] | None) -> bool:
    """Front matter ``hide_when_not_applicable: true`` (owner-written)."""
    return bool(meta) and meta.get("hide_when_not_applicable") is True  # type: ignore[union-attr]
