"""What a principal may see of the catalog (fix F1, ARCH §5.3).

The gate that decides whether a call may run (``auth.scopes.entry_allowed``: effect,
``msg:read`` for ``sensitive_output`` tools, a tool's own scope) also decides what is
shown: ``tools/list``, ``search_tools`` hits, ``get_tool``, capability map lines, the
``self://catalog`` resource and direct-name routing. A read-only connection never sees a
write or send tool, and a connection with an upstream allow-list never sees other
upstreams.

The allow-list is read from ``Principal.upstream_allow`` when the auth layer sets it
(``None`` = all upstreams, ARCH §16 ``client_connection.upstream_allow``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from selfmcp_core.contracts import CatalogEntry, Principal
from selfmcp_core.contracts.connectors import is_reserved_tool
from selfmcp_core.contracts.scopes import effect_allowed_by_mode, upstream_mode
from selfmcp_server.auth.scopes import entry_allowed


def upstream_allow(principal: Principal) -> frozenset[str] | None:
    """The connection's upstream allow-list (ids or namespaces), or None for "all"."""
    return principal.upstream_allow


def upstream_allowed(principal: Principal, upstream_id: str, namespace: str) -> bool:
    if upstream_mode(principal, upstream_id, namespace) == "off":  # ADR 0099
        return False
    allow = upstream_allow(principal)
    return allow is None or upstream_id in allow or namespace in allow


def can_see(principal: Principal, entry: CatalogEntry) -> bool:
    if is_reserved_tool(entry.name):  # __setup/__health/__notify: never client-visible
        return False
    if not upstream_allowed(principal, entry.upstream_id, entry.namespace):
        return False
    mode = upstream_mode(principal, entry.upstream_id, entry.namespace)
    if not effect_allowed_by_mode(mode, str(entry.effect)):  # ADR 0099: read only, no send
        return False
    return entry_allowed(principal, entry)


def visible(principal: Principal, entries: Iterable[CatalogEntry]) -> list[CatalogEntry]:
    return [e for e in entries if can_see(principal, e)]


def view_key(principal: Principal) -> str:
    """Cache key part: everything ``can_see`` depends on besides the entry itself."""
    allow = upstream_allow(principal)
    parts = [principal.kind, ",".join(sorted(principal.scopes)),
             "*" if allow is None else ",".join(sorted(allow)),
             ",".join(f"{k}={m}" for k, m in sorted(principal.upstream_modes))]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]
