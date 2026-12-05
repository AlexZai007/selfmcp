"""Tool call log (PLAN M1 Interfaces, ARCH §12.1). Args are never recorded, only a hash."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from selfmcp_core.contracts.types import CallStatus


@dataclass
class CallRecord:  # mirrors the tool_call table
    ts: datetime
    call_id: str
    client_connection_id: UUID | None
    client_family: str
    client_mode: str
    protocol_version: str
    tool: str  # exposed name as called (may be a hallucinated name)
    upstream: str | None
    tier: str
    via: str
    args_hash: bytes  # HMAC-SHA256(server_log_key, canonical_json(args with $secret refs))
    args_size: int
    duration_ms: int
    status: CallStatus
    error_code: str | None = None
    result_size: int = 0
    draft_id: str | None = None
    job_id: str | None = None
    note_commit: str | None = None
    normalize_fixes: list[str] = field(default_factory=list)
    eval_run_id: str | None = None
    principal_kind: str = "owner"  # owner|guest (M7)
    device_id: UUID | None = None  # ADR 0004
    # v3 (fix F8, ARCH §5.5): "owner" | "guest:<uuid>"; None only for M1-era rows.
    principal_id: str | None = None
    client_verified: bool = False
    # M7 (ADR 0088): set for guest calls from the guest principal, never from input.
    space_id: UUID | None = None
    link_id: UUID | None = None


class CallLog(Protocol):
    async def record(self, rec: CallRecord) -> None: ...  # non-blocking, batched
    async def usage(self, since: datetime) -> dict[str, list[datetime]]: ...  # eval excluded
