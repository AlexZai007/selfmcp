"""Effect classification (ARCH §4.4): unclassified = ``send``; annotations only raise.

Sources, in order: the provider's declared effect (builtins), then owner rules
(``{"read": [glob], "write": [...], "send": [...]}``; when several match, the most
severe wins). Then MCP annotations may raise the result, never lower it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from typing import Any

from selfmcp_core.contracts import Effect

RANK: dict[Effect, int] = {"read": 0, "write": 1, "send": 2}
EFFECTS: tuple[Effect, ...] = ("read", "write", "send")


def _max(a: Effect, b: Effect) -> Effect:
    return a if RANK[a] >= RANK[b] else b


def from_rules(name: str, rules: Mapping[str, Sequence[str]] | None) -> Effect | None:
    found: Effect | None = None
    for effect in EFFECTS:
        if any(fnmatchcase(name, pat) for pat in (rules or {}).get(effect, ())):
            found = effect if found is None else _max(found, effect)
    return found


def raise_by_annotations(effect: Effect, annotations: Mapping[str, Any] | None) -> Effect:
    a = annotations or {}
    read_only = a.get("readOnlyHint") is True
    if a.get("readOnlyHint") is False or a.get("destructiveHint") is True:
        effect = _max(effect, "write")
    if a.get("openWorldHint") is True and not read_only:
        effect = _max(effect, "send")
    return effect


def classify(name: str, *, declared: Effect | None,
             rules: Mapping[str, Sequence[str]] | None,
             annotations: Mapping[str, Any] | None) -> Effect:
    base = declared or from_rules(name, rules) or "send"
    return raise_by_annotations(base, annotations)


def looks_read_only(annotations: Mapping[str, Any] | None) -> bool:
    """Hint for the owner (panel Inbox, CLI): never applied automatically."""
    return bool(annotations and annotations.get("readOnlyHint") is True)
