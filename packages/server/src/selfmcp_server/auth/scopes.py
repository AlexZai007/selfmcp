"""Capability scopes and consent presets (ARCH §5.3).

The rules are data in ``selfmcp_core.contracts.scopes`` (M3 split, ADR 0040); this module is
the server's face of them: the OAuth grant, the consent presets (Full assistant, Read-only,
Custom) and the per-entry gate (``entry_allowed``) the dispatcher and every catalog view
share. ``"mcp"`` means "everything a client may hold"; the full preset carries it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

from selfmcp_core.contracts import scopes as contract
from selfmcp_core.contracts.scopes import ToolNeeds

if TYPE_CHECKING:
    from selfmcp_core.contracts import CatalogEntry, Principal

Preset = Literal["full", "read-only", "custom"]

ALL_ACCESS = contract.ALL_ACCESS
GRANULAR = contract.GRANULAR
ADMIN = contract.ADMIN  # panel only, never granted to an MCP client

PRESETS: dict[str, frozenset[str]] = dict(contract.PRESETS)
CUSTOM = "custom"
CONSENT_PRESETS: tuple[str, ...] = (*PRESETS, CUSTOM)
PRESET_TITLES = contract.PRESET_TITLES
SCOPES_SUPPORTED: tuple[str, ...] = (ALL_ACCESS, *GRANULAR)
# Shown as checkboxes on the consent page for the Custom preset, in this order.
CUSTOM_CHOICES: tuple[tuple[str, str], ...] = (
    ("notes:read", "Read notes"),
    ("notes:write", "Write notes"),
    ("tools:read", "Call read-only tools"),
    ("tools", "Call tools that change things"),
    ("send", "Prepare drafts of sends (each still needs your approval)"),
    ("msg:read", "Read messages and mail"),
    ("vault:use", "Use vault secrets in calls (values are never shown)"),
    ("vault:reveal", "Ask to reveal a vault value (each needs your approval)"),
    ("connectors:write", "Write connector code (install still needs your approval)"),
)
MAX_ALLOW = 64


ScopeError = contract.ScopeError


def preset_scopes(preset: str) -> frozenset[str]:
    try:
        return PRESETS[preset]
    except KeyError:
        raise ScopeError(f"unknown preset '{preset}' (known: {sorted(PRESETS)})") from None


def parse(scope: str | None) -> frozenset[str]:
    return frozenset(s for s in (scope or "").split() if s)


def grant(allowed: frozenset[str], requested: frozenset[str]) -> frozenset[str]:
    """What a client gets: ``allowed`` narrowed by an explicit request.

    No request, or a request for ``mcp``, means "whatever the owner allowed". A request
    that shares nothing with ``allowed`` raises (``invalid_scope``).
    """
    if not requested or ALL_ACCESS in requested:
        return allowed
    if ALL_ACCESS in allowed:
        got = frozenset(s for s in requested if s in GRANULAR)
    else:
        # A wider allowed scope covers the narrower one a client asks for (``tools``
        # implies ``tools:read``); the client still gets only what it requested.
        got = frozenset(contract.expand(allowed)) & requested & frozenset(GRANULAR)
    if not got:
        raise ScopeError("none of the requested scopes can be granted")
    return got


def render(scopes: frozenset[str]) -> str:
    return " ".join(sorted(scopes))


def allows(scopes: Iterable[str], effect: str | None, namespace: str | None = None) -> bool:
    """May a credential with ``scopes`` run a tool with this ``effect``? (effect gate only)

    read: ``tools:read`` or ``tools`` (notes: also ``notes:read``/``notes:write``);
    write: ``tools`` (notes: also ``notes:write``); send and unclassified: ``tools`` + ``send``.
    ``mcp`` allows everything.
    """
    return contract.allows(scopes, ToolNeeds(effect, namespace))


def principal_allows(principal: Principal, effect: str | None,
                     namespace: str | None = None) -> bool:
    """``allows`` for a ``Principal``; guests (M7) are never allowed through this gate."""
    return contract.principal_allows(principal, ToolNeeds(effect, namespace))


# ---- per-entry gate (M3): effect + sensitive_output + the tool's own scope

def needs_of(entry: CatalogEntry, *, uses_secret: bool = False) -> ToolNeeds:
    """What one catalog entry requires. A builtin is matched to ``TOOL_SCOPES`` by its
    exposed name, its native name or ``<namespace>_<name>`` (``vault__reveal``)."""
    tool = next((n for n in (entry.exposed_name, entry.name,
                             f"{entry.namespace}_{entry.name}")
                 if n in contract.TOOL_SCOPES), None)
    return ToolNeeds(effect=entry.effect, namespace=entry.namespace, tool=tool,
                     sensitive_output=entry.sensitive_output, uses_secret=uses_secret)


def entry_allowed(principal: Principal, entry: CatalogEntry) -> bool:
    return contract.principal_allows(principal, needs_of(entry))


def entry_missing(principal: Principal, entry: CatalogEntry, *,
                  uses_secret: bool = False) -> tuple[str, ...]:
    """Scopes to name in ``insufficient_scope``; the whole requirement for a guest."""
    return contract.principal_missing(principal, needs_of(entry, uses_secret=uses_secret))


# ---- consent (ARCH §5.3: Full assistant, Read-only, Custom; upstream allow-list)

def custom_scopes(picked: Iterable[str]) -> frozenset[str]:
    """The Custom preset: any non-empty set of granular scopes. ``mcp``, ``admin`` and
    ``device:facts`` cannot be picked."""
    s = frozenset(p.strip() for p in picked if p and p.strip())
    if not s:
        raise ScopeError("pick at least one permission for a custom connection")
    if extra := s - frozenset(GRANULAR):
        raise ScopeError(f"not available for a custom connection: {sorted(extra)}")
    return contract.validate_grant(s)


def consent_scopes(preset: str, picked: Iterable[str] = ()) -> frozenset[str]:
    """What the owner allowed on the consent page (before narrowing by the request)."""
    if preset == CUSTOM:
        return custom_scopes(picked)
    return preset_scopes(preset)


def preset_of(scopes: Iterable[str]) -> str:
    return contract.preset_of(scopes)


def parse_upstream_allow(raw: str | Iterable[str] | None) -> list[str] | None:
    """Per-connection upstream allow-list from a form field or CLI option: instance ids or
    namespaces, comma or space separated. Empty = None = every upstream."""
    if raw is None:
        return None
    parts = raw.replace(",", " ").split() if isinstance(raw, str) else list(raw)
    out = sorted({p.strip() for p in parts if p and p.strip()})
    if not out:
        return None
    if len(out) > MAX_ALLOW or any(len(p) > 80 or not p.isprintable() for p in out):
        raise ScopeError("upstream allow-list is too long or malformed")
    return out
