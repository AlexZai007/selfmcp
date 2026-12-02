"""Capability scopes and consent presets (ARCH §5.3).

``"mcp"`` means "everything"; the full preset carries it, read-only does not.
``allows`` / ``principal_allows`` is the coarse per-effect gate every tool call must pass
(the dispatcher calls it before running a tool); finer per-scope checks land in M2.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from selfmcp_core.contracts import Principal

Preset = Literal["full", "read-only"]

ALL_ACCESS = "mcp"
GRANULAR = ("notes:read", "notes:write", "tools", "tools:read", "send", "msg:read",
            "vault:use", "vault:reveal", "deploy", "fed")
ADMIN = "admin"  # panel only, never granted to an MCP client

PRESETS: dict[str, frozenset[str]] = {
    "full": frozenset({ALL_ACCESS, *GRANULAR}),
    "read-only": frozenset({"notes:read", "tools:read"}),
}
SCOPES_SUPPORTED: tuple[str, ...] = (ALL_ACCESS, *GRANULAR)


class ScopeError(ValueError):
    pass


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
        got = allowed & requested
    if not got:
        raise ScopeError("none of the requested scopes can be granted")
    return got


def render(scopes: frozenset[str]) -> str:
    return " ".join(sorted(scopes))


def allows(scopes: frozenset[str], effect: str | None, namespace: str | None = None) -> bool:
    """May a credential with ``scopes`` run a tool with this ``effect``?

    read: ``tools:read`` or ``tools`` (notes: also ``notes:read``/``notes:write``);
    write: ``tools`` (notes: also ``notes:write``); send and unclassified: ``tools`` + ``send``.
    ``mcp`` allows everything.
    """
    if ALL_ACCESS in scopes:
        return True
    if effect == "read":
        if namespace == "notes" and scopes & {"notes:read", "notes:write"}:
            return True
        return bool(scopes & {"tools", "tools:read"})
    if effect == "write":
        return "tools" in scopes or (namespace == "notes" and "notes:write" in scopes)
    return "tools" in scopes and "send" in scopes  # send, or None (= treated as send)


def principal_allows(principal: Principal, effect: str | None,
                     namespace: str | None = None) -> bool:
    """``allows`` for a ``Principal``; guests (M7) are never allowed through this gate."""
    return principal.kind == "owner" and allows(principal.scopes, effect, namespace)
