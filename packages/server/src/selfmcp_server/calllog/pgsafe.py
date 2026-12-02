"""Make model- or upstream-controlled values safe to store in Postgres.

Postgres rejects NUL (``\\x00``) in ``text`` and ``\\u0000`` in ``jsonb``. A value the model
chose (a hallucinated tool name) or an upstream returned must never make an insert fail,
so every such string is cleaned before it is written. NUL becomes U+FFFD.
"""

from __future__ import annotations

from typing import Any

NUL = "\x00"
REPLACEMENT = "\ufffd"


def safe_text(value: str, limit: int | None = None) -> str:
    out = value.replace(NUL, REPLACEMENT) if NUL in value else value
    return out[:limit] if limit is not None and len(out) > limit else out


def safe_opt(value: str | None, limit: int | None = None) -> str | None:
    return None if value is None else safe_text(value, limit)


def safe_json(obj: Any) -> Any:
    """Copy of a JSON-like value with NUL removed from every string (keys included)."""
    if isinstance(obj, str):
        return safe_text(obj)
    if isinstance(obj, dict):
        return {safe_text(str(k)): safe_json(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [safe_json(v) for v in obj]
    return obj
