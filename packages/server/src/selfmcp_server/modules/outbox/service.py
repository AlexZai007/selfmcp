"""Outbox stub (PLAN M1 WS4, ARCH §7.2): ``send`` calls become drafts; the owner approves
from the CLI (M2: passkey). Args are stored sealed, with ``$secret`` refs (never values);
secrets are re-injected when the approved draft executes."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Protocol

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import (
    Approval,
    CallContext,
    CatalogEntry,
    Draft,
    DraftStatus,
    ToolResult,
)
from selfmcp_core.ids import draft_id as new_draft_id
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.modules.outbox.crypto import Sealer
from selfmcp_server.modules.outbox.store import DraftRow, DraftStore

log = logging.getLogger(__name__)


class OutboxError(Exception):
    code = "outbox_error"


class DraftNotFound(OutboxError):
    code = "draft_not_found"


class DraftNotPending(OutboxError):
    code = "draft_not_pending"


class DraftExpired(OutboxError):
    code = "draft_expired"


class DraftExecutor(Protocol):
    """Implemented by the gateway dispatcher: run an approved draft once."""

    async def execute_draft(self, exposed_name: str, args: dict[str, Any],
                            connection_id: uuid.UUID | None, *,
                            catalog_id: int | None = None) -> ToolResult: ...


INTERRUPTED = {"error": "sending was interrupted; the message may or may not have gone out",
               "code": "interrupted"}


def pending_text(draft: Draft) -> str:
    """Tool result text for a new draft (ARCH §7.2, U17). M1: approval by CLI."""
    where = (f"approve here: {draft.approve_url}" if draft.approve_url
             else f"approve it with: selfmcp outbox approve {draft.id}")
    return (f'NOT SENT YET. Tell the owner: "Draft {draft.id} is ready - {where}". '
            "Do not call status in a loop; check once if the owner asks.")


def pending_result(draft: Draft) -> ToolResult:
    return ToolResult.text(pending_text(draft), structured={
        "status": "pending_confirmation", "draft_id": draft.id,
        "expires_at": draft.expires_at.isoformat(), "approve_url": draft.approve_url})


class OutboxService:
    def __init__(self, store: DraftStore, sealer: Sealer, *,
                 executor: Callable[[], DraftExecutor | None],
                 ttl: timedelta = timedelta(hours=24), preview_chars: int = 600,
                 sending_stale: timedelta = timedelta(minutes=16),
                 clock: Clock = system_clock, scrubber: Scrubber | None = None) -> None:
        self.store = store
        self.sealer = sealer
        self._executor = executor
        self.ttl = ttl
        self.preview_chars = preview_chars
        # A draft still ``sending`` this long after approval lost its process (hard timeout
        # 15 min + margin): it is reported as failed/interrupted.
        self.sending_stale = sending_stale
        self.clock = clock
        self.scrubber = scrubber or default_scrubber

    @staticmethod
    def _aad(draft_id: str) -> bytes:
        return draft_id.encode("ascii")

    def _draft(self, row: DraftRow) -> Draft:
        status: DraftStatus = row.status  # type: ignore[assignment]
        now = self.clock.now()
        result = row.result
        if status == "pending" and row.expires_at <= now:
            status = "expired"
        elif status == "sending" and (row.decided_at or row.created_at) + self.sending_stale <= now:
            status, result = "failed", dict(INTERRUPTED)
        return Draft(id=row.id, catalog_id=row.catalog_id, exposed_name=row.exposed_name,
                     status=status, created_at=row.created_at, expires_at=row.expires_at,
                     approve_url=None, result=result)

    # ---- Outbox contract
    async def create_draft(self, entry: CatalogEntry, args: dict[str, Any],
                           ctx: CallContext) -> Draft:
        now = self.clock.now()
        did = new_draft_id()
        preview = self.scrubber.scrub(json.dumps(args, ensure_ascii=False, sort_keys=True,
                                                 default=str))[: self.preview_chars]
        row = DraftRow(id=did, catalog_id=entry.id, exposed_name=entry.exposed_name,
                       connection_id=ctx.principal.connection_id,
                       args_ct=self.sealer.seal(args, aad=self._aad(did)),
                       preview_ct=self.sealer.seal({"tool": entry.exposed_name,
                                                    "args": preview}, aad=self._aad(did)),
                       status="pending", created_at=now, expires_at=now + self.ttl,
                       idempotency_key=did)
        await self.store.insert(row)
        log.info("draft created", extra={"fields": {"draft_id": did,
                                                    "tool": entry.exposed_name}})
        return self._draft(row)

    async def approve(self, draft_id: str, approval: Approval) -> None:
        row = await self.store.get(draft_id)
        if row is None:
            raise DraftNotFound(draft_id)
        now = self.clock.now()
        if row.status == "pending" and row.expires_at <= now:
            await self.store.transition(draft_id, "pending", "expired")
            raise DraftExpired(draft_id)
        if not approval.approve:
            if not await self.store.transition(draft_id, "pending", "rejected",
                                               decided_by=approval.decided_by,
                                               decided_at=approval.decided_at):
                raise DraftNotPending(f"{draft_id} is {row.status}")
            return
        # Compare-and-set: a second approve (retry, double click) never sends twice. The
        # expiry is part of the same UPDATE, so a draft approved at its expiry never goes out.
        if not await self.store.transition(draft_id, "pending", "sending",
                                           decided_by=approval.decided_by,
                                           decided_at=approval.decided_at,
                                           not_expired_at=now):
            fresh = await self.store.get(draft_id)
            if fresh is not None and fresh.status == "pending":
                await self.store.transition(draft_id, "pending", "expired")
                raise DraftExpired(draft_id)
            raise DraftNotPending(f"{draft_id} is {fresh.status if fresh else row.status}")
        executor = self._executor()
        if executor is None:
            await self.store.transition(draft_id, "sending", "failed", result={
                "error": "no executor available", "code": "no_executor"})
            raise OutboxError("no dispatcher can execute drafts in this process")
        try:
            args = self.sealer.open(row.args_ct, aad=self._aad(draft_id))
            res = await executor.execute_draft(row.exposed_name, args, row.connection_id,
                                               catalog_id=row.catalog_id)
        except Exception as exc:
            await self.store.transition(draft_id, "sending", "failed", result={
                "error": self.scrubber.scrub(f"{type(exc).__name__}: {exc}"),
                "code": str(getattr(exc, "code", "error"))})
            raise
        except BaseException:  # cancelled / shutting down: never leave it in ``sending``
            await self.store.transition(draft_id, "sending", "failed", result=dict(INTERRUPTED))
            raise
        result = self.scrubber.scrub_obj({"content": res.content, "structured": res.structured,
                                          "is_error": res.is_error})
        await self.store.transition(draft_id, "sending", "failed" if res.is_error else "sent",
                                    result=result)

    # ---- helpers for status / CLI
    async def get(self, draft_id: str) -> Draft | None:
        row = await self.store.get(draft_id)
        return self._draft(row) if row else None

    async def connection_of(self, draft_id: str) -> uuid.UUID | None:
        """The client connection that created the draft (for non-owner status checks)."""
        row = await self.store.get(draft_id)
        return row.connection_id if row else None

    async def list(self, status: str | None = "pending", limit: int = 50) -> list[Draft]:
        return [self._draft(r) for r in await self.store.list(status, limit)]

    async def preview(self, draft_id: str) -> dict[str, Any] | None:
        row = await self.store.get(draft_id)
        if row is None or row.preview_ct is None:
            return None
        out: dict[str, Any] = self.sealer.open(row.preview_ct, aad=self._aad(draft_id))
        return out
