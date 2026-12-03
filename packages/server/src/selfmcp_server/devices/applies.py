"""Applicability of notes and skills to the calling device (ARCH §5.5, §8.5, §9).

Front matter ``applies_to`` (any match) and ``requires`` (all present) is evaluated against
the call's device facts. Results flag, they never hide (facts are untrusted hints, IMP-3):
``applies`` / ``does_not_apply (missing: ...)`` / ``unknown (no facts)``.

``applies_to`` items: ``device:<id>`` (names are resolved to ids by
``spec_from_front_matter``; an unresolved name never matches), ``os:<os>``, ``surface:account``,
``surface:computer``, ``surface:cloud``. ``requires`` items: an app name, ``app:<name>``,
``account:<provider>``, ``local_mcp:<name>``, ``shell:<name>``, ``os:<os>``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts.devices import (
    ApplicabilityResult,
    AppliesSpec,
    DeviceView,
)
from selfmcp_server.devices.facts import safe_fact_value

_SURFACE = {"computer": "surface:computer", "account_surface": "surface:account",
            "cloud_session": "surface:cloud"}
_REQ_PREFIX = {"app": "apps", "account": "accounts", "local_mcp": "local_mcps",
               "shell": "shell", "os": "os"}
MAX_ITEMS = 32


class SpecError(ValueError):
    pass


def _items(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SpecError(f"{field} must be a list of strings")
    out = tuple(v.strip() for v in value if v.strip())
    if len(out) > MAX_ITEMS:
        raise SpecError(f"{field}: at most {MAX_ITEMS} items")
    return out


def spec_from_front_matter(meta: Mapping[str, Any] | None,
                           device_ids: Mapping[str, str] | None = None) -> AppliesSpec:
    """Front matter → spec. ``device_ids`` maps device names to ids, so names are resolved
    at index time and renaming a device never changes matching (ARCH §5.5)."""
    if not meta:
        return AppliesSpec()
    applies = _items(meta.get("applies_to"), "applies_to")
    requires = _items(meta.get("requires"), "requires")
    if device_ids:
        lowered = {k.lower(): v for k, v in device_ids.items()}
        applies = tuple(
            f"device:{lowered.get(a[7:].lower(), a[7:])}" if a.startswith("device:") else a
            for a in applies)
    return AppliesSpec(applies_to=applies, requires=requires)


def _is_id(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _os_names(device: DeviceView) -> set[str]:
    return ({device.os.lower()} if device.os else set()) | set(device.values("os"))


def _undetermined(item: str, device: DeviceView) -> bool:
    """An ``applies_to`` item whose answer is not known for this device: an OS item when
    the OS was never recorded, or a device name that was not resolved to an id."""
    prefix, _, name = item.partition(":")
    if prefix == "os":
        return not _os_names(device)
    return prefix == "device" and not _is_id(name)


def _has(device: DeviceView, item: str) -> bool:
    prefix, sep, name = item.partition(":")
    if sep and prefix in _REQ_PREFIX:
        key = _REQ_PREFIX[prefix]
        if key == "os":
            return name.lower() in _os_names(device)
        return name.lower() in device.values(key)  # type: ignore[arg-type]
    return item.lower() in device.values("apps")


class Applicability:
    """``ApplicabilityChecker`` (``contracts.devices``)."""

    def applies(self, spec: AppliesSpec, device: DeviceView | None) -> ApplicabilityResult:
        if not spec.applies_to and not spec.requires:
            return ApplicabilityResult("applies")
        if device is None:
            return ApplicabilityResult("unknown")
        if spec.applies_to:
            # Matching is by id only: renaming a device never changes it (ARCH §5.5).
            tags = {f"device:{str(device.id).lower()}", _SURFACE.get(device.kind, "")}
            tags |= {f"os:{o}" for o in _os_names(device)}
            wanted = {a.lower() for a in spec.applies_to}
            if not tags & wanted:
                # Any-match: if some item cannot be decided (OS never reported, name not
                # resolved), the answer is unknown, never "missing" (ADR 0018 #5, 0026 #8).
                if any(_undetermined(a, device) for a in wanted):
                    return ApplicabilityResult("unknown")
                return ApplicabilityResult("does_not_apply", ("applies_to",))
        if not spec.requires:
            return ApplicabilityResult("applies")
        if not device.facts:
            # No facts reported yet (or an account surface): unknown, never "missing".
            return ApplicabilityResult("unknown")
        absent = [r for r in spec.requires if not _has(device, r)]
        missing = tuple(r for r in absent if not _undetermined(r, device))
        if missing:
            return ApplicabilityResult("does_not_apply", missing)
        if absent:  # only an OS requirement on a device whose OS was never recorded
            return ApplicabilityResult("unknown")
        return ApplicabilityResult("applies")


def _show(item: str) -> str:
    """Requirement names come from owner-written front matter; render only safe names."""
    prefix, sep, name = item.partition(":")
    if sep and prefix == "account":
        return f"{name} account" if safe_fact_value(name.lower()) else "an account"
    shown = name if sep else item
    return shown if safe_fact_value(shown.lower()) else "a required capability"


def describe(result: ApplicabilityResult) -> str:
    """Short phrase for lists: ``not on this device: missing safari``."""
    if result.status == "applies":
        return ""
    if result.status == "unknown":
        return "unknown on this device: no facts reported"
    if result.missing == ("applies_to",):
        return "not for this device"
    return "not on this device: missing " + ", ".join(_show(m) for m in result.missing)


def skill_preamble(spec: AppliesSpec, device: DeviceView | None,
                   checker: Applicability | None = None) -> str:
    """First line ``get_skill`` prepends (ARCH §5.5). Empty when there is nothing to say."""
    if not spec.applies_to and not spec.requires:
        return ""
    res = (checker or Applicability()).applies(spec, device)
    expects = ", ".join(_show(r) for r in spec.requires) or "a specific device"
    if res.status == "applies":
        return ""
    if res.status == "unknown":
        return (f"This skill expects: {expects}. It is unknown whether this device has them; "
                "ask the owner before following device-specific steps.")
    if res.missing == ("applies_to",):
        return ("This skill is meant for another device. Tell the owner instead of "
                "improvising.")
    name = device.name if device is not None else "this device"
    return (f"This skill expects: {expects}. This device ({name}) is missing: "
            + ", ".join(_show(m) for m in res.missing)
            + ". Tell the owner instead of improvising.")


def flag(spec: AppliesSpec, device: DeviceView | None,
         checker: Applicability | None = None) -> dict[str, Any]:
    """Fields notes_search / notes_read add to a hit (flag, not hide; ARCH §8.5)."""
    res = (checker or Applicability()).applies(spec, device)
    if res.status == "applies":
        return {"applies": True}
    if res.status == "unknown":
        return {"applies": None}
    return {"applies": False, "missing": [_show(m) for m in res.missing
                                          if m != "applies_to"]}


if TYPE_CHECKING:  # static conformance
    from selfmcp_core.contracts.devices import ApplicabilityChecker

    _c: ApplicabilityChecker = Applicability()
