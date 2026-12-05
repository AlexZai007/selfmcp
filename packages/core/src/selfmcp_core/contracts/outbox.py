"""Outbox for send-effect calls (PLAN M1 Interfaces, ARCH §7.2).

M1: CLI approval stub. M3: ``Approval.from_token`` — a draft is approved only with a
consumed ``ApprovalToken`` for ``("draft.approve", draft_id)``; ``method="cli"`` is refused
outside tests and the dev profile.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.approvals import ApprovalToken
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
    # M3 (real outbox): who asked, for which instance, and the notices already sent.
    upstream_id: str | None = None
    principal_id: str = "owner"
    title: str | None = None  # core-written one-liner for the Inbox ("Send via <instance>")
    tainted: bool = False  # drafted because the session was tainted, not because of effect
    expiring_notified: bool = False
    expired_notified: bool = False


@dataclass(frozen=True)
class Approval:
    """Proof that the owner approved. M1: ``method="cli"``; M2: passkey / TOTP."""

    method: Literal["cli", "passkey", "totp", "telegram"]
    decided_by: str
    decided_at: datetime
    evidence: dict[str, Any] = field(default_factory=dict)
    approve: bool = True  # False = reject
    token: ApprovalToken | None = field(default=None, repr=False)  # M3: the human factor

    @classmethod
    def from_token(cls, token: ApprovalToken, *, approve: bool = True) -> Approval:
        if token.action != "draft.approve":
            raise ValueError("not a draft approval token")
        return cls(method=token.method, decided_by="owner", decided_at=token.issued_at,
                   evidence={"challenge_id": token.challenge_id,
                             "credential_id": token.credential_id},
                   approve=approve, token=token)


class Outbox(Protocol):
    async def create_draft(self, entry: CatalogEntry, args: dict[str, Any],
                           ctx: CallContext) -> Draft: ...
    async def approve(self, draft_id: str, approval: Approval) -> None: ...


class OutboxAdmin(Outbox, Protocol):
    """What the approve page, the panel Inbox and the expiry job need (M3)."""

    async def get(self, draft_id: str) -> Draft | None: ...
    async def list(self, status: str | None = "pending",
                   limit: int = 50) -> Sequence[Draft]: ...
    async def preview(self, draft_id: str) -> dict[str, Any] | None: ...  # decrypted, scrubbed
    async def expire_due(self, now: datetime) -> Sequence[Draft]: ...  # pending -> expired
    async def expiring(self, now: datetime, within_s: int) -> Sequence[Draft]: ...  # not notified
