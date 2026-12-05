"""Scopes after the M3 split (ARCH §5.3, S1; ADR 0040). Pure rules, no I/O.

M1 had one coarse gate per effect (``server/auth/scopes.py``). M3 adds the capability
scopes: a call needs every scope ``required_scopes`` returns. ``mcp`` stays the catch-all
for MCP clients (everything except ``admin`` and ``device:facts``). Guests never pass
(IMP-10): ``principal_missing`` returns the whole requirement for them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, get_args

from selfmcp_core.contracts.auth import Principal

Scope = Literal[
    "mcp", "notes:read", "notes:write", "tools", "tools:read", "send", "msg:read",
    "vault:use", "vault:reveal", "connectors:write", "device:facts", "deploy", "fed", "admin",
    "git",  # M4: owner git remote /git/notes.git, static token, only alone (ADR 0050)
]
ALL_ACCESS = "mcp"
ADMIN = "admin"  # panel session only; never granted to an MCP client or a static token
DEVICE_FACTS = "device:facts"  # helper token: exactly this scope (ADR 0020 #30)
GIT = "git"  # notes git remote token: exactly this scope (ADR 0050)
SOLO_SCOPES: frozenset[str] = frozenset({DEVICE_FACTS, GIT})
ALL_SCOPES: frozenset[str] = frozenset(get_args(Scope))
# What ``mcp`` stands for, and what a client may be granted one by one.
GRANULAR: tuple[str, ...] = (
    "notes:read", "notes:write", "tools", "tools:read", "send", "msg:read", "vault:use",
    "vault:reveal", "connectors:write", "deploy", "fed",
)
MCP_EXPANSION: frozenset[str] = frozenset(GRANULAR)
NEVER_FOR_CLIENTS: frozenset[str] = frozenset({ADMIN})

Preset = Literal["full", "read-only", "custom"]
PRESETS: dict[str, frozenset[str]] = {
    "full": frozenset({ALL_ACCESS, *GRANULAR}),  # "Full assistant"
    "read-only": frozenset({"notes:read", "tools:read"}),
}
PRESET_TITLES: dict[str, str] = {"full": "Full assistant", "read-only": "Read-only",
                                 "custom": "Custom"}

NOTES_NS = "notes"
# Builtin tools with their own scope on top of the effect gate (ARCH §5.3, §6.5).
TOOL_SCOPES: dict[str, str] = {
    "vault_reveal": "vault:reveal", "vault_totp": "vault:reveal",
    "vault_add": "vault:use", "vault_list": "vault:use",
    "vault_update": "vault:use", "vault_delete": "vault:use",  # ADR 0096
    "events_recent": "msg:read",
    "connectors_scaffold": "connectors:write", "connectors_write_file": "connectors:write",
    "connectors_test": "connectors:write", "connectors_install": "connectors:write",
    "catalog_annotate": "tools",  # M4: words-only catalog write (ARCH §3.8)
}


class ScopeError(ValueError):
    pass


def expand(scopes: Iterable[str]) -> frozenset[str]:
    """``mcp`` spelled out. ``tools`` implies ``tools:read``; ``notes:write`` implies
    ``notes:read``. ``admin``, ``device:facts`` and ``git`` are never implied."""
    s = set(scopes)
    if ALL_ACCESS in s:
        s |= MCP_EXPANSION
    if "tools" in s:
        s.add("tools:read")
    if "notes:write" in s:
        s.add("notes:read")
    return frozenset(s)


def preset_of(scopes: Iterable[str]) -> Preset:
    s = frozenset(scopes)
    for name in ("full", "read-only"):
        if s == PRESETS[name]:
            return name  # type: ignore[return-value]
    return "custom"


def validate_grant(scopes: Iterable[str]) -> frozenset[str]:
    """Scopes a client connection or static token may hold. ``device:facts`` and ``git``
    only alone."""
    s = frozenset(scopes)
    if unknown := s - ALL_SCOPES:
        raise ScopeError(f"unknown scopes: {sorted(unknown)}")
    if s & NEVER_FOR_CLIENTS:
        raise ScopeError("admin is a panel scope and cannot be granted to a client")
    for solo in sorted(SOLO_SCOPES):
        if solo in s and s != {solo}:
            raise ScopeError(f"{solo} cannot be combined with other scopes")
    return s


@dataclass(frozen=True)
class ToolNeeds:
    """What the dispatcher knows about one call before running it."""

    effect: str | None  # None = unclassified = treated as send
    namespace: str | None = None
    tool: str | None = None  # builtin name, for TOOL_SCOPES
    sensitive_output: bool = False  # connector tool hint (raise-only, ARCH §4.2)
    uses_secret: bool = False  # the call carries a ``$secret`` reference (fix F2)


def required_scopes(needs: ToolNeeds) -> tuple[frozenset[str], ...]:
    """Requirement in conjunctive form: every group must intersect the granted scopes."""
    groups: list[frozenset[str]] = []
    notes = needs.namespace == NOTES_NS
    if needs.effect == "read":
        groups.append(frozenset({"tools:read", "tools"} | ({"notes:read"} if notes else set())))
    elif needs.effect == "write":
        groups.append(frozenset({"tools"} | ({"notes:write"} if notes else set())))
    else:  # send, or unclassified
        groups += [frozenset({"tools"}), frozenset({"send"})]
    if needs.sensitive_output:
        groups.append(frozenset({"msg:read"}))
    if needs.uses_secret:
        groups.append(frozenset({"vault:use"}))
    if needs.tool in TOOL_SCOPES:
        groups.append(frozenset({TOOL_SCOPES[needs.tool]}))
    return tuple(groups)


def missing(scopes: Iterable[str], needs: ToolNeeds) -> tuple[str, ...]:
    """Scopes to name in ``insufficient_scope`` (one per unmet group, the narrowest)."""
    have = expand(scopes)
    order: tuple[str, ...] = ("tools:read", "tools", "send", "msg:read", "vault:use",
                              "vault:reveal", "connectors:write")
    if needs.namespace == NOTES_NS:
        order = ("notes:read", "notes:write", *order)
    out = []
    for group in required_scopes(needs):
        if not group & have:
            out.append(next((s for s in order if s in group), sorted(group)[0]))
    return tuple(out)


def allows(scopes: Iterable[str], needs: ToolNeeds) -> bool:
    return not missing(scopes, needs)


def principal_missing(principal: Principal, needs: ToolNeeds) -> tuple[str, ...]:
    return missing(principal.scopes if principal.kind == "owner" else (), needs)


def principal_allows(principal: Principal, needs: ToolNeeds) -> bool:
    return principal.kind == "owner" and allows(principal.scopes, needs)


ACCESS_MODES = ("off", "read", "nosend", "on")  # most to least restrictive (ADR 0099)


def upstream_mode(principal: Principal, upstream_id: str, namespace: str | None) -> str:
    """The owner's access mode for this upstream on this device / client (ADR 0099):
    the most restrictive rule that names its id or namespace; "on" without one."""
    found = [m for k, m in principal.upstream_modes
             if k == upstream_id or (namespace is not None and k == namespace)]
    return min(found, key=ACCESS_MODES.index) if found else "on"


def effect_allowed_by_mode(mode: str, effect: str) -> bool:
    if mode == "off":
        return False
    if mode == "read":
        return effect == "read"
    if mode == "nosend":
        return effect != "send"
    return True


def upstream_allowed(principal: Principal, upstream_id: str, namespace: str | None) -> bool:
    """Per-connection upstream allow-list (ids or namespaces); None = every upstream.
    An upstream the owner switched off for this device or client is never allowed."""
    if upstream_mode(principal, upstream_id, namespace) == "off":
        return False
    allow = principal.upstream_allow
    return allow is None or upstream_id in allow or (namespace is not None
                                                     and namespace in allow)
