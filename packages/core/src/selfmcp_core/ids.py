"""Opaque identifiers with readable prefixes (``j_`` job, ``d_`` draft, ``c_`` call)."""

from __future__ import annotations

import secrets
import uuid


def new_id(prefix: str, nbytes: int = 12) -> str:
    return f"{prefix}_{secrets.token_urlsafe(nbytes)}"


def job_id() -> str:
    return new_id("j")


def draft_id() -> str:
    return new_id("d")


def call_id() -> str:
    return new_id("c")


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()
