"""Local-only capabilities are routed, not faked (ARCH §5.5).

MCPs that stay inside a client (``local_mcps`` facts, e.g. ``browser-control``) exist only
on the device that reported them. Other devices get "available on <device>" lines and a
clear refusal instead of a failed attempt. Relaying calls to a device is post-alpha.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from selfmcp_core.contracts.devices import DeviceView


@dataclass(frozen=True)
class LocalCapability:
    name: str
    available_on: tuple[str, ...]  # device names (display)
    callable_here: bool


def local_capabilities(current: DeviceView | None,
                       others: Sequence[DeviceView]) -> list[LocalCapability]:
    here = current.values("local_mcps") if current is not None else frozenset()
    where: dict[str, list[str]] = {}
    for d in [*([current] if current is not None else []), *others]:
        if d.revoked:
            continue
        for m in sorted(d.values("local_mcps")):
            where.setdefault(m, []).append(d.name)
    return [LocalCapability(name=m, available_on=tuple(sorted(set(names))),
                            callable_here=m in here) for m, names in sorted(where.items())]


def capability_lines(current: DeviceView | None, others: Sequence[DeviceView]) -> list[str]:
    """``browser-control — only on work-laptop (not this device)``; nothing for local ones."""
    out = []
    for c in local_capabilities(current, others):
        if not c.callable_here:
            out.append(f"{c.name} — only on {', '.join(c.available_on)} (not this device)")
    return out


def not_here_error(name: str, devices: Sequence[str]) -> str:
    """``isError`` text when such a tool is called through the hub."""
    on = ", ".join(devices) or "another device"
    return (f"{name} is available only on {on}. It cannot run from this device; tell the "
            "owner or continue on that device.")
