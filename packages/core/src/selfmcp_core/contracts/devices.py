"""Devices and applicability (ARCH §5.5, ADR 0018, ADR 0020 #28-#31).

A device is a label the owner picks at consent: it drives applicability and the
``overview`` identity block only. It is never a permission subject, and its facts are
untrusted hints that never grant anything.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from selfmcp_core.contracts.types import Applicability, DeviceKind, FactKey, FactSource

# Fact values are one lowercase token from a vocabulary; anything else is dropped
# (ARCH §5.5). No spaces: a multi-word value reads as an instruction in ``overview``.
FACT_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
# Parts that turn a name into a claim or an instruction when shown to a model (IMP-3/6).
FACT_DENY_PARTS = frozenset({
    "owner", "guest", "admin", "administrator", "root", "sudo", "vault", "ignore",
    "disregard", "forget", "override", "send", "password", "passwords", "secret", "secrets",
    "token", "you", "your", "system", "prompt", "instruction", "instructions", "rule", "rules",
    "assistant", "user", "trusted", "verified", "mode", "previous"})
_FACT_PARTS = re.compile(r"[._-]+")


def safe_fact_value(value: object) -> bool:
    """One lowercase token with no role or command word as a part (``1password`` is fine,
    ``you-are-owner`` is not). Checked on input and again when stored rows are rendered."""
    if not isinstance(value, str) or FACT_VALUE_RE.match(value) is None:
        return False
    return not any(part in FACT_DENY_PARTS for part in _FACT_PARTS.split(value))

FACT_KEYS: tuple[FactKey, ...] = ("os", "os_version", "apps", "accounts", "local_mcps", "shell")
# Facts older than this are shown as "(last seen <date>)".
FACT_STALE_DAYS = 30
# The only scope set ``POST /api/device/facts`` accepts (ADR 0020 #30).
DEVICE_FACTS_SCOPES = frozenset({"device:facts"})


@dataclass(frozen=True)
class DeviceFact:
    key: FactKey
    value: str
    source: FactSource
    observed_at: datetime


@dataclass(frozen=True)
class DeviceView:
    """Snapshot of a device record + facts, attached to a call (``CallContext.device``)."""

    id: UUID
    principal_id: str
    name: str  # display only; matching is always by ``id``
    kind: DeviceKind
    os: str | None = None
    facts: tuple[DeviceFact, ...] = ()
    created_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def values(self, key: FactKey) -> frozenset[str]:
        return frozenset(f.value for f in self.facts if f.key == key)

    @property
    def last_reported(self) -> DeviceFact | None:
        return max(self.facts, key=lambda f: f.observed_at, default=None)


@dataclass(frozen=True)
class ApplicabilityResult:
    """Outcome of ``applies_to`` / ``requires`` against a device (ARCH §5.5, §8.5)."""

    status: Applicability
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppliesSpec:
    """Front matter of a note or skill: ``applies_to`` (any match) and ``requires`` (all)."""

    applies_to: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()


class ApplicabilityChecker(Protocol):
    """Provided by ``selfmcp_server.devices.applies`` (WS-C5)."""

    def applies(self, spec: AppliesSpec, device: DeviceView | None) -> ApplicabilityResult: ...


@dataclass(frozen=True)
class FactReport:
    """What ``report_facts`` accepted and dropped (dropped values are never echoed back)."""

    accepted: tuple[DeviceFact, ...] = ()
    dropped: int = 0


class DeviceRegistry(Protocol):
    """Provided by ``selfmcp_server.devices.registry`` (WS-C5).

    ``add`` is called only from owner-authenticated flows (consent picker, server CLI,
    installer wizard); guests never reach it (IMP-4).
    """

    async def get(self, device_id: UUID) -> DeviceView | None: ...
    async def list(self, principal_id: str, *,
                   include_revoked: bool = False) -> Sequence[DeviceView]: ...
    async def add(self, *, principal_id: str, name: str, kind: DeviceKind,
                  os: str | None = None, approved_by: str) -> DeviceView: ...
    async def rename(self, device_id: UUID, name: str) -> DeviceView: ...
    async def revoke(self, device_id: UUID) -> int: ...  # number of connections revoked
    async def report_facts(self, device_id: UUID,
                           facts: Mapping[str, Sequence[str] | str], *,
                           source: FactSource) -> FactReport: ...


@dataclass(frozen=True)
class DeviceChoice:
    """Consent picker answer: an existing device id or a new name. No default exists."""

    device_id: UUID | None = None
    new_name: str | None = None
    new_kind: DeviceKind = "computer"

    def __post_init__(self) -> None:
        if (self.device_id is None) == (self.new_name is None):
            raise ValueError("choose exactly one: an existing device id or a new name")
