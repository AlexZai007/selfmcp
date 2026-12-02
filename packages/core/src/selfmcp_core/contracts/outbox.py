"""Outbox for send-effect calls (PLAN M1 Interfaces, ARCH §7.2). M1: CLI approval stub."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.catalog import CatalogEntry
from selfmcp_core.contracts.dispatch import CallContext

DraftStatus = Literal["pending", "approved", "rejected", "expired", "sending", "sent", "failed"]


@dataclass
class Draft:
    id: str  # "d_..."
    catalog_id: int
    exposed_name: str
    status: DraftStatus
    created_at: datetime
    expires_at: datetime
    approve_url: str | None = None
    result: dict[str, Any] | None = None


@dataclass(frozen=True)
class Approval:
    """Proof that the owner approved. M1: ``method="cli"``; M2: passkey / TOTP."""

    method: Literal["cli", "passkey", "totp"]
    decided_by: str
    decided_at: datetime
    evidence: dict[str, Any] = field(default_factory=dict)
    approve: bool = True  # False = reject


class Outbox(Protocol):
    async def create_draft(self, entry: CatalogEntry, args: dict[str, Any],
                           ctx: CallContext) -> Draft: ...
    async def approve(self, draft_id: str, approval: Approval) -> None: ...
