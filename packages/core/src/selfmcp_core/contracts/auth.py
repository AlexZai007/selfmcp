"""Who is calling (PLAN M1 Interfaces)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from selfmcp_core.contracts.types import ClientFamily, Mode


@dataclass(frozen=True)
class Principal:
    connection_id: UUID
    client_family: ClientFamily
    client_label: str
    mode: Mode
    scopes: frozenset[str]  # M1: {"mcp"} = all; M2 splits (ARCH §5.3)
    token_kind: Literal["static", "oauth"]
    eval_run_id: str | None = None
    kind: Literal["owner", "guest"] = "owner"  # guest used from M7
    space_id: UUID | None = None
    link_id: UUID | None = None
    # ADR 0004: device the credential is bound to (set at token issue, never from client
    # input). None until device registration exists (M2/M5).
    device_id: UUID | None = None
