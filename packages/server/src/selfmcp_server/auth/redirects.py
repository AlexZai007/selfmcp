"""Redirect URI rules: https anywhere, or http on loopback with any port (RFC 8252 §7.3)."""

from __future__ import annotations

from urllib.parse import urlsplit

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback(uri: str) -> bool:
    try:
        u = urlsplit(uri)
        return u.scheme == "http" and (u.hostname or "") in LOOPBACK_HOSTS
    except ValueError:
        return False


def valid_redirect_uri(uri: str) -> bool:
    try:
        u = urlsplit(uri)
        _ = u.port
    except ValueError:
        return False
    if u.fragment or not u.hostname or u.username or u.password:
        return False
    if u.scheme == "https":
        return True
    return u.scheme == "http" and u.hostname in LOOPBACK_HOSTS


def redirect_matches(registered: str, requested: str) -> bool:
    """Exact match, except loopback URIs where only the port may differ."""
    if registered == requested:
        return True
    if not (is_loopback(registered) and is_loopback(requested)):
        return False
    a, b = urlsplit(registered), urlsplit(requested)
    return (a.scheme, a.hostname, a.path or "/", a.query) == (b.scheme, b.hostname,
                                                              b.path or "/", b.query)
