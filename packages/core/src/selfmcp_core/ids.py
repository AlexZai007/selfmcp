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


def challenge_id() -> str:
    return new_id("ch")


def vault_item_id() -> str:
    return new_id("v")


def inbox_question_id() -> str:
    return new_id("q")


def inbox_notice_id() -> str:
    return new_id("n")


# ---- M4 (ADR 0050)

def file_id() -> str:
    """Files store id; matches ``contracts.files.FILE_ID_RE``."""
    return new_id("f", 16)


def registry_snapshot_id() -> str:
    return new_id("rs")


def annotation_id() -> str:
    return new_id("an")
