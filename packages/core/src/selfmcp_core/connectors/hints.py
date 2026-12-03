"""Trust-gated hints and effects (ARCH §4.2 "Hints are trust-gated", ADR 0020 #3).

Below ``curated``, manifest hints, tags and effects are review **proposals**: off until the
owner enables them (``approved``). ``sensitive_output`` can only raise, so it is always
honoured. ``cold_start_pin`` is honoured for ``first_party``/``curated`` only, max 2 per
instance. ``timeout_s`` is capped at 15 min below curated.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from selfmcp_core.connectors.manifest import Manifest
from selfmcp_core.connectors.trust import is_trusted
from selfmcp_core.contracts.types import Effect, Trust

MAX_COLD_START_PINS = 2
UNTRUSTED_TIMEOUT_CAP_S = 15 * 60
UNREVIEWED_TAG_WEIGHT = 0.5

# Hint keys a proposal can carry; the owner approves them as "<tool>.<key>".
PROPOSABLE = ("long_running", "timeout_s", "tags", "secret_args", "effect")


@dataclass(frozen=True)
class Proposal:
    tool: str  # a tool name or an effects glob
    key: str  # one of PROPOSABLE, or "cold_start_pin" (never enabled below curated)
    value: Any

    @property
    def ref(self) -> str:
        return f"{self.tool}.{self.key}"


@dataclass(frozen=True)
class ToolHints:
    """What core actually applies for one tool."""

    effect: Effect
    sensitive_output: bool = False
    long_running: bool = False
    timeout_s: int | None = None
    cold_start_pin: bool = False
    tags_en: tuple[str, ...] = ()
    tags_ru: tuple[str, ...] = ()
    tag_weight: float = 1.0
    secret_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class GatedManifest:
    manifest: Manifest
    trust: Trust
    approved: frozenset[str] = frozenset()
    proposals: tuple[Proposal, ...] = ()
    cold_start_pins: tuple[str, ...] = ()
    badge: bool = False
    publisher_note: str = ""
    _cache: dict[str, ToolHints] = field(default_factory=dict, compare=False, repr=False)

    def for_tool(self, tool: str) -> ToolHints:
        if tool not in self._cache:
            self._cache[tool] = _hints(self, tool)
        return self._cache[tool]


def _effect(g: GatedManifest, tool: str) -> Effect:
    declared = g.manifest.effects.of(tool)
    if is_trusted(g.trust):
        return declared
    # Below curated every tool is `send` until the owner approves the declared effect,
    # either per tool or per glob it matched.
    if f"{tool}.effect" in g.approved:
        return declared
    for glob in getattr(g.manifest.effects, declared):
        if f"{glob}.effect" in g.approved and fnmatchcase(tool, glob):
            return declared
    return "send"


def _hints(g: GatedManifest, tool: str) -> ToolHints:
    h = g.manifest.tool_hints.get(tool)
    eff = _effect(g, tool)
    if h is None:
        return ToolHints(effect=eff)
    trusted = is_trusted(g.trust)

    def on(key: str) -> bool:
        return trusted or f"{tool}.{key}" in g.approved

    timeout = h.timeout_s if on("timeout_s") else None
    if timeout is not None and not trusted:
        timeout = min(timeout, UNTRUSTED_TIMEOUT_CAP_S)
    tags_on = on("tags")
    return ToolHints(
        effect=eff,
        sensitive_output=h.sensitive_output,  # raise-only: always honoured
        long_running=h.long_running and on("long_running"),
        timeout_s=timeout,
        cold_start_pin=tool in g.cold_start_pins,
        tags_en=tuple(h.tags_en),
        tags_ru=tuple(h.tags_ru),
        tag_weight=1.0 if tags_on else UNREVIEWED_TAG_WEIGHT,
        secret_args=tuple(h.secret_args) if on("secret_args") else (),
    )


def gate(manifest: Manifest, trust: Trust, *,
         approved: Collection[str] = ()) -> GatedManifest:
    """Apply trust gating. ``approved`` holds owner-enabled proposal refs (``tool.key``)."""
    trusted = is_trusted(trust)
    pins = tuple(sorted(t for t, h in manifest.tool_hints.items() if h.cold_start_pin)
                 )[:MAX_COLD_START_PINS] if trusted else ()
    proposals: list[Proposal] = []
    if not trusted:
        for eff in ("read", "write", "send"):
            for glob in getattr(manifest.effects, eff):
                if eff != "send":  # `send` is already the default; nothing to approve
                    proposals.append(Proposal(glob, "effect", eff))
        for tool, h in sorted(manifest.tool_hints.items()):
            if h.cold_start_pin:
                proposals.append(Proposal(tool, "cold_start_pin", True))
            if h.long_running:
                proposals.append(Proposal(tool, "long_running", True))
            if h.timeout_s is not None:
                proposals.append(Proposal(tool, "timeout_s",
                                          min(h.timeout_s, UNTRUSTED_TIMEOUT_CAP_S)))
            if h.tags_en or h.tags_ru:
                proposals.append(Proposal(tool, "tags", {"en": h.tags_en, "ru": h.tags_ru}))
            if h.secret_args:
                proposals.append(Proposal(tool, "secret_args", list(h.secret_args)))
    note = "" if trusted or manifest.publisher is None else (
        f"Publisher “{manifest.publisher.name}” is claimed by the package, "
        "not verified.")
    return GatedManifest(manifest=manifest, trust=trust,
                         approved=frozenset(a for a in approved
                                            if not a.endswith(".cold_start_pin")),
                         proposals=tuple(proposals), cold_start_pins=pins, badge=trusted,
                         publisher_note=note)
