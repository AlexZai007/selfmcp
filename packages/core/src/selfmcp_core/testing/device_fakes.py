"""In-memory fakes for devices (ARCH §5.5). Not a spec of WS-C5's registry or applies()."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from selfmcp_core.contracts.devices import (
    FACT_KEYS,
    ApplicabilityResult,
    AppliesSpec,
    DeviceFact,
    DeviceView,
    FactReport,
    safe_fact_value,
)
from selfmcp_core.contracts.types import DeviceKind, FactKey, FactSource


def device_view(
    name: str = "test-laptop",
    *,
    kind: DeviceKind = "computer",
    os: str | None = "macos",
    facts: Mapping[str, Sequence[str] | str] | None = None,
    source: FactSource = "installer",
    principal_id: str = "owner",
    device_id: uuid.UUID | None = None,
    observed_at: datetime | None = None,
) -> DeviceView:
    """Build a device snapshot; ``facts`` like ``{"apps": ["safari"], "os": "macos"}``."""
    at = observed_at or datetime.now(UTC)
    out: list[DeviceFact] = []
    for key, vals in (facts or {}).items():
        for v in [vals] if isinstance(vals, str) else vals:
            out.append(DeviceFact(key=key, value=v, source=source,  # type: ignore[arg-type]
                                  observed_at=at))
    return DeviceView(id=device_id or uuid.uuid4(), principal_id=principal_id, name=name,
                      kind=kind, os=os, facts=tuple(out), created_at=at)


def clean_facts(facts: Mapping[str, Sequence[str] | str], source: FactSource,
                now: datetime) -> FactReport:
    """Vocabulary filter: unknown keys and values outside ``FACT_VALUE_RE`` are dropped."""
    accepted: list[DeviceFact] = []
    dropped = 0
    for key, vals in facts.items():
        values = [vals] if isinstance(vals, str) else list(vals)
        if key not in FACT_KEYS:
            dropped += len(values)
            continue
        fkey: FactKey = key  # type: ignore[assignment]
        for v in values:
            if safe_fact_value(v):
                accepted.append(DeviceFact(fkey, v, source, now))
            else:
                dropped += 1
    return FactReport(accepted=tuple(accepted), dropped=dropped)


class FakeDeviceRegistry:
    """``DeviceRegistry`` in memory. ``add`` trusts its caller (owner-auth flows only)."""

    def __init__(self) -> None:
        self.devices: dict[uuid.UUID, DeviceView] = {}

    async def get(self, device_id: uuid.UUID) -> DeviceView | None:
        return self.devices.get(device_id)

    async def list(self, principal_id: str, *,
                   include_revoked: bool = False) -> Sequence[DeviceView]:
        return [d for d in self.devices.values()
                if d.principal_id == principal_id and (include_revoked or not d.revoked)]

    async def add(self, *, principal_id: str, name: str, kind: DeviceKind,
                  os: str | None = None, approved_by: str) -> DeviceView:
        d = DeviceView(id=uuid.uuid4(), principal_id=principal_id, name=name, kind=kind,
                       os=os, created_at=datetime.now(UTC))
        self.devices[d.id] = d
        return d

    async def rename(self, device_id: uuid.UUID, name: str) -> DeviceView:
        d = replace(self.devices[device_id], name=name)
        self.devices[device_id] = d
        return d

    async def revoke(self, device_id: uuid.UUID) -> int:
        self.devices[device_id] = replace(self.devices[device_id],
                                          revoked_at=datetime.now(UTC))
        return 0

    async def report_facts(self, device_id: uuid.UUID,
                           facts: Mapping[str, Sequence[str] | str], *,
                           source: FactSource) -> FactReport:
        d = self.devices.get(device_id)
        if d is None or d.revoked:
            raise KeyError(device_id)
        rep = clean_facts(facts, source, datetime.now(UTC))
        keys = {f.key for f in rep.accepted}
        kept = tuple(f for f in d.facts if f.key not in keys)
        self.devices[device_id] = replace(d, facts=kept + rep.accepted)
        return rep


class FakeApplicability:
    """Simple ``ApplicabilityChecker``: ``device:<id>``, ``os:<os>``, ``surface:account``
    in ``applies_to``; ``requires`` items are app / ``account:x`` / ``local_mcp:x`` names.
    Devices match by id only (a rename never changes matching); an ``os:`` item on a
    device whose OS is not known gives ``unknown``, never ``does_not_apply``."""

    def applies(self, spec: AppliesSpec, device: DeviceView | None) -> ApplicabilityResult:
        if device is None or (not device.facts and device.kind == "account_surface"):
            if spec.applies_to or spec.requires:
                return ApplicabilityResult("unknown")
            return ApplicabilityResult("applies")
        if spec.applies_to:
            os_known = bool(device.os) or bool(device.values("os"))
            tags = {f"device:{device.id}"}
            if os_known:
                tags |= {f"os:{device.os}"} | {f"os:{v}" for v in device.values("os")}
            if device.kind == "account_surface":
                tags.add("surface:account")
            if not tags & set(spec.applies_to):
                if not os_known and any(a.startswith("os:") for a in spec.applies_to):
                    return ApplicabilityResult("unknown")
                return ApplicabilityResult("does_not_apply", ("applies_to",))
        have = (device.values("apps") | {f"account:{a}" for a in device.values("accounts")}
                | {f"local_mcp:{m}" for m in device.values("local_mcps")})
        missing = tuple(r for r in spec.requires if r not in have)
        if missing:
            return ApplicabilityResult("does_not_apply", missing)
        return ApplicabilityResult("applies")


if TYPE_CHECKING:  # static conformance checks (mypy skips tests/)
    from selfmcp_core.contracts.devices import ApplicabilityChecker, DeviceRegistry

    _d: DeviceRegistry = FakeDeviceRegistry()
    _a: ApplicabilityChecker = FakeApplicability()
