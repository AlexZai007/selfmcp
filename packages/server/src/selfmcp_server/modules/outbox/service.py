"""Outbox (PLAN M3 WS-Gateway, ARCH §7.2, ADR 0041): ``send`` calls — and calls held back
by session taint — become drafts. A draft goes out only after the owner's human factor
(``ApprovalToken`` for ``("draft.approve", draft_id)``, consumed here right before the
send). Args and preview are sealed at rest with ``$secret`` refs, never values; secrets are
re-injected when the approved draft executes.

An approved send runs in its own task with a hard timeout shorter than ``sending_stale``:
a closed browser tab does not cancel it, a hung upstream does not hold it forever, and a
success that arrives after the sweep called it ``interrupted`` is still recorded as sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
from selfmcp_core.contracts.approvals import ApprovalAction, ApprovalService
from selfmcp_core.contracts.inbox import Inbox, InboxItem
from selfmcp_core.ids import draft_id as new_draft_id
from selfmcp_core.ids import inbox_notice_id
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.modules.outbox.crypto import (
    FILE_KEY_ID,
    FileSealer,
    Sealer,
    SealError,
    Sealers,
)
from selfmcp_server.modules.outbox.ledger import MemoryLedger, SendLedger
from selfmcp_server.modules.outbox.store import DraftRow, DraftStore

log = logging.getLogger(__name__)
ACTION: ApprovalAction = "draft.approve"


class OutboxError(Exception):
    code = "outbox_error"


class DraftNotFound(OutboxError):
    code = "draft_not_found"


class DraftNotPending(OutboxError):
    code = "draft_not_pending"


class DraftExpired(OutboxError):
    code = "draft_expired"


class ApprovalRequired(OutboxError):
    """No valid human factor came with the approval (ARCH §7.1)."""

    code = "approval_required"


class ConnectionRevoked(OutboxError):
    """The connection that made the draft was revoked: its drafts never go out."""

    code = "connection_revoked"


class PreviewIncomplete(OutboxError):
    """The stored preview does not show every argument, so the owner cannot have seen what
    would be sent."""

    code = "preview_incomplete"


class DraftExecutor(Protocol):
    """Implemented by the gateway dispatcher: run an approved draft once."""

    async def execute_draft(self, exposed_name: str, args: dict[str, Any],
                            connection_id: uuid.UUID | None, *,
                            catalog_id: int | None = None,
                            def_hash: str | None = None) -> ToolResult: ...


class DraftNotifier(Protocol):
    """The notify service of the connectors module (ADR 0035), as far as drafts need it."""

    async def draft_expiring(self, draft_id: str) -> Any: ...
    async def draft_expired(self, draft_id: str) -> Any: ...


INTERRUPTED = {"error": "sending was interrupted; the message may or may not have gone out",
               "code": "interrupted"}
TIMED_OUT = {"error": "the service did not answer in time; the message may or may not have "
                      "gone out", "code": "interrupted"}
REVOKED = {"error": "the connection that made this draft was revoked; it was not sent",
           "code": "connection_revoked"}
LINK_GONE = {"error": "the share link that made this request was revoked or expired; it "
                      "was not sent", "code": "link_revoked"}
ALREADY_ATTEMPTED = {
    "error": "this draft was already sent or attempted before the database was restored; "
             "it was not sent again", "code": "already_attempted"}


SEND_TITLE = "Send via "


def pending_text(draft: Draft, *, cli: bool = True) -> str:
    """Tool result text for a new draft (ARCH §7.2, U17). ``cli`` = the CLI may approve
    without a factor here (dev/test); never name a command this server would refuse."""
    held = draft.tainted and not (draft.title or "").startswith(SEND_TITLE)
    what = "NOT DONE YET" if held else "NOT SENT YET"
    if draft.approve_url:
        where = f"approve here: {draft.approve_url}"
    elif cli:
        where = f"approve it with: selfmcp outbox approve {draft.id}"
    else:
        return (f'{what}. Tell the owner: "Draft {draft.id} is saved, but approvals are '
                'not available on this server, so it cannot be approved yet (the '
                'approvals module is not enabled)". Do not retry the call.')
    return (f'{what}. Tell the owner: "Draft {draft.id} is ready - {where}". '
            "Do not call status in a loop; check once if the owner asks.")


def pending_result(draft: Draft, *, cli: bool = True) -> ToolResult:
    return ToolResult.text(pending_text(draft, cli=cli), structured={
        "status": "pending_confirmation", "draft_id": draft.id,
        "expires_at": draft.expires_at.isoformat(), "approve_url": draft.approve_url,
        "approvable": bool(draft.approve_url) or cli})


def draft_title(entry: CatalogEntry, instance_title: str | None, tainted: bool) -> str:
    """Core-written one-liner. Only the instance title (owner-visible, set at install) and
    the namespace go in; nothing from the call's arguments."""
    where = (instance_title or entry.namespace or "a connector").strip()[:60]
    # A send made while the session is tainted is still a send (the flag adds a warning).
    held = tainted and entry.effect != "send"
    return f"Confirm a call to {where}" if held else f"{SEND_TITLE}{where}"


@dataclass
class SweepReport:
    expired: list[str] = field(default_factory=list)
    expiring: list[str] = field(default_factory=list)
    interrupted: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)


class OutboxService:
    def __init__(self, store: DraftStore, sealer: Sealer | Sealers, *,
                 executor: Callable[[], DraftExecutor | None],
                 ttl: timedelta = timedelta(hours=24), preview_chars: int = 20_000,
                 sending_stale: timedelta = timedelta(minutes=16),
                 send_timeout: timedelta = timedelta(minutes=15),
                 approve_truncated: bool = False,
                 clock: Clock = system_clock, scrubber: Scrubber | None = None,
                 approvals: Callable[[], ApprovalService | None] = lambda: None,
                 allow_cli: bool = True,
                 approve_base_url: Callable[[], str | None] = lambda: None,
                 ledger: SendLedger | None = None,
                 notifier: Callable[[], DraftNotifier | None] = lambda: None,
                 inbox: Callable[[], Inbox | None] = lambda: None,
                 expiring_notice: timedelta = timedelta(hours=1),
                 dedupe: bool = True) -> None:
        self.store = store
        if isinstance(sealer, Sealer):
            file_sealer = FileSealer(sealer)
            sealer = Sealers(lambda: file_sealer, {FILE_KEY_ID: file_sealer})
            self._mac: Callable[[bytes], str] = file_sealer.inner.mac
        else:
            self._mac = _file_mac(sealer)
        self.sealers = sealer
        self._executor = executor
        self.ttl = ttl
        self.preview_chars = preview_chars
        # The send itself is cut at ``send_timeout``; a draft still ``sending`` after
        # ``sending_stale`` lost its process and is reported as failed/interrupted. The
        # sweep must never call a send that is still inside its timeout interrupted.
        self.send_timeout = send_timeout
        self.sending_stale = max(sending_stale, send_timeout + timedelta(seconds=30))
        self.approve_truncated = approve_truncated
        self._sends: set[asyncio.Task[None]] = set()
        self.clock = clock
        self.scrubber = scrubber or default_scrubber
        self._approvals = approvals
        self.allow_cli = allow_cli
        self._base_url = approve_base_url
        self.ledger: SendLedger = ledger or MemoryLedger()
        self._notifier = notifier
        self._inbox = inbox
        self.expiring_notice = expiring_notice
        self.dedupe = dedupe

    @staticmethod
    def _aad(draft_id: str) -> bytes:
        return draft_id.encode("ascii")

    def _approve_url(self, draft_id: str) -> str | None:
        base = self._base_url()
        return f"{base.rstrip('/')}/i/{draft_id}" if base else None

    def _draft(self, row: DraftRow) -> Draft:
        status: DraftStatus = row.status  # type: ignore[assignment]
        now = self.clock.now()
        result = row.result
        if status == "pending" and row.expires_at <= now:
            status = "expired"
        elif status == "sending" and self._started(row) + self.sending_stale <= now:
            status, result = "failed", dict(INTERRUPTED)
        return Draft(id=row.id, catalog_id=row.catalog_id, exposed_name=row.exposed_name,
                     status=status, created_at=row.created_at, expires_at=row.expires_at,
                     approve_url=self._approve_url(row.id) if status == "pending" else None,
                     result=result, upstream_id=row.upstream_id,
                     principal_id=row.principal_id, title=row.title, tainted=row.tainted,
                     expiring_notified=row.expiring_notified_at is not None,
                     expired_notified=row.expired_notified_at is not None)

    @staticmethod
    def _started(row: DraftRow) -> datetime:
        return row.sending_at or row.decided_at or row.created_at

    # ---- Outbox contract
    async def create_draft(self, entry: CatalogEntry, args: dict[str, Any],
                           ctx: CallContext, *, tainted: bool = False,
                           instance_title: str | None = None) -> Draft:
        """A repeat of the same call (same connection, tool definition and arguments) while
        the first draft is still pending returns that draft: a model retry never puts two
        copies of one message in front of the owner."""
        now = self.clock.now()
        did = new_draft_id()
        canon = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        digest = self._mac("\x1f".join([
            str(ctx.principal.connection_id), ctx.principal_id, str(entry.id),
            entry.def_hash, "t" if tainted else "s", canon]).encode("utf-8"))
        title = draft_title(entry, instance_title, tainted)
        sealer = self.sealers.primary()
        aad = self._aad(did)
        # The owner approves what the preview shows: it holds every argument in full. Only
        # past ``preview_chars`` is it cut, and then it says so (and approval is refused
        # unless ``approve_truncated``); a value the scrubber hid is flagged too.
        scrubbed = self.scrubber.scrub(canon)
        hidden = max(0, len(scrubbed) - self.preview_chars)
        preview = {"tool": entry.exposed_name, "title": title, "effect": entry.effect,
                   "tainted": tainted, "upstream_id": entry.upstream_id,
                   "args": scrubbed[: self.preview_chars], "truncated": hidden > 0,
                   "hidden_chars": hidden, "redacted": scrubbed != canon}
        row = DraftRow(id=did, catalog_id=entry.id, exposed_name=entry.exposed_name,
                       connection_id=ctx.principal.connection_id,
                       args_ct=await sealer.seal(args, aad=aad),
                       preview_ct=await sealer.seal(preview, aad=aad),
                       status="pending", created_at=now, expires_at=now + self.ttl,
                       idempotency_key=f"{digest}.{did}", upstream_id=entry.upstream_id,
                       principal_id=ctx.principal_id, def_hash=entry.def_hash or None,
                       title=title, key_id=sealer.key_id, tainted=tainted,
                       link_id=ctx.principal.link_id if ctx.principal.is_guest else None)
        stored = await self.store.insert(row, dedupe=self.dedupe, now=now)
        log.info("draft created" if stored.id == did else "draft repeated",
                 extra={"fields": {"draft_id": stored.id, "tool": entry.exposed_name,
                                   "tainted": tainted}})
        return self._draft(stored)

    async def _authorize(self, draft_id: str, approval: Approval) -> None:
        """The human factor. A token is consumed (single use) for exactly this draft; a
        bare ``Approval`` claiming a passkey proves nothing and is refused."""
        token = approval.token
        if token is None:
            if approval.method == "cli" and self.allow_cli:
                return
            raise ApprovalRequired(
                "a draft is approved with a passkey or authenticator code on its approve "
                "page" if approval.method == "cli" else "approval carries no proof")
        if token.method != approval.method or not token.covers(ACTION, draft_id):
            raise ApprovalRequired("the approval is for something else")
        approvals = self._approvals()
        if approvals is None:
            raise ApprovalRequired("approvals are not available in this configuration")
        await approvals.consume(token, ACTION, draft_id)  # raises ApprovalError subclasses

    async def approve(self, draft_id: str, approval: Approval) -> None:
        try:
            await self._decide(draft_id, approval)
        finally:
            # Whatever happened (sent, refused, expired, rejected), a token offered for
            # this draft is dead afterwards: no caller can leave a verified one live.
            token = approval.token
            approvals = self._approvals()
            if token is not None and approvals is not None and token.covers(ACTION, draft_id):
                with contextlib.suppress(Exception):
                    await asyncio.shield(approvals.consume(token, ACTION, draft_id))

    async def _decide(self, draft_id: str, approval: Approval) -> None:
        row = await self.store.get(draft_id)
        if row is None:
            raise DraftNotFound(draft_id)
        now = self.clock.now()
        if row.status == "pending" and row.expires_at <= now:
            await self.store.transition(draft_id, "pending", "expired")
            raise DraftExpired(draft_id)
        method: str = approval.method
        if not approval.approve:
            # Rejecting never sends, so it needs no factor (the page/panel/CLI gate it).
            # The audit trail names a factor only when one was presented for this draft.
            token = approval.token
            proven = token is not None and token.method == method and token.covers(
                ACTION, draft_id)
            if not proven and method != "cli":
                method = str(approval.evidence.get("via") or "none")[:40]
            if not await self.store.transition(draft_id, "pending", "rejected",
                                               decided_by=approval.decided_by,
                                               decided_at=approval.decided_at,
                                               approval_method=method):
                raise DraftNotPending(f"{draft_id} is {row.status}")
            return
        if row.status != "pending":
            raise DraftNotPending(f"{draft_id} is {row.status}")
        if row.connection_id is not None and await self.store.connection_revoked(
                row.connection_id):
            # Revoking a connection revokes what it left behind (checked before the factor
            # is spent, and again by nobody: a rejected draft cannot come back).
            await self.store.transition(draft_id, "pending", "rejected",
                                        result=dict(REVOKED), decided_by="system",
                                        decided_at=now, approval_method="revoked")
            raise ConnectionRevoked(REVOKED["error"])
        if row.principal_id.startswith("guest:") and (
                row.link_id is None or not await self.store.link_active(row.link_id, now)):
            # A guest's request dies with its share link (G22): revoke rejects pending
            # drafts in the same transaction; this catches any that slipped past it.
            await self.store.transition(draft_id, "pending", "rejected",
                                        result=dict(LINK_GONE), decided_by="system",
                                        decided_at=now, approval_method="revoked")
            raise ConnectionRevoked(LINK_GONE["error"])
        if not self.approve_truncated and await self._preview_cut(row):
            raise PreviewIncomplete(
                "the arguments are longer than the stored preview, so they cannot be "
                "reviewed in full; reject this draft and ask for a shorter one")
        await self._authorize(draft_id, approval)
        # Compare-and-set: a second approve (retry, double click) never sends twice. The
        # expiry is part of the same UPDATE, so a draft approved at its expiry never goes out.
        if not await self.store.transition(
                draft_id, "pending", "sending", decided_by=approval.decided_by,
                decided_at=approval.decided_at, not_expired_at=now,
                approval_id=approval.token.challenge_id if approval.token else None,
                approval_method=method, sending_at=now):
            fresh = await self.store.get(draft_id)
            if fresh is not None and fresh.status == "pending":
                await self.store.transition(draft_id, "pending", "expired")
                raise DraftExpired(draft_id)
            raise DraftNotPending(f"{draft_id} is {fresh.status if fresh else row.status}")
        if not await asyncio.to_thread(self.ledger.claim, row.idempotency_key):
            await self.store.transition(draft_id, "sending", "failed",
                                        result=dict(ALREADY_ATTEMPTED))
            raise OutboxError(ALREADY_ATTEMPTED["error"])
        executor = self._executor()
        if executor is None:
            await asyncio.to_thread(self.ledger.release, row.idempotency_key)
            await self.store.transition(draft_id, "sending", "failed", result={
                "error": "no executor available", "code": "no_executor"})
            raise OutboxError("no dispatcher can execute drafts in this process")
        # Detached: the send belongs to the approval, not to the HTTP request that carried
        # it. The caller waits for the outcome, but its cancellation (closed tab, proxy
        # timeout) does not cancel the send.
        task = asyncio.get_running_loop().create_task(self._send(row, executor),
                                                      name=f"outbox-send-{draft_id}")
        self._sends.add(task)
        task.add_done_callback(self._send_done)
        await asyncio.shield(task)

    def _send_done(self, task: asyncio.Task[None]) -> None:
        self._sends.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved: the row already carries the outcome

    async def _send(self, row: DraftRow, executor: DraftExecutor) -> None:
        draft_id = row.id
        try:
            args = await self.sealers.for_key(row.key_id).open(row.args_ct,
                                                               aad=self._aad(draft_id))
            res = await asyncio.wait_for(
                executor.execute_draft(row.exposed_name, args, row.connection_id,
                                       catalog_id=row.catalog_id, def_hash=row.def_hash),
                self.send_timeout.total_seconds())
        except TimeoutError as exc:
            await self._finish(draft_id, "failed", dict(TIMED_OUT))
            raise OutboxError(TIMED_OUT["error"]) from exc
        except Exception as exc:
            result = {"error": self.scrubber.scrub(f"{type(exc).__name__}: {exc}"),
                      "code": str(getattr(exc, "code", "error"))}
            if getattr(exc, "nothing_sent", False) or isinstance(exc, SealError):
                # Refused before any upstream call: the ledger must not remember a send
                # that never started. A locked vault is the owner's to fix, so the draft
                # waits for a new approval instead of dying.
                await asyncio.to_thread(self.ledger.release, row.idempotency_key)
                if getattr(exc, "retryable", False) and await self.store.transition(
                        draft_id, "sending", "pending", result=result):
                    raise
            await self._finish(draft_id, "failed", result)
            raise
        except BaseException:  # cancelled / shutting down: never leave it in ``sending``
            await asyncio.shield(self._finish(draft_id, "failed", dict(INTERRUPTED)))
            raise
        result = self.scrubber.scrub_obj({"content": res.content, "structured": res.structured,
                                          "is_error": res.is_error})
        await self._finish(draft_id, "failed" if res.is_error else "sent", result,
                           sent_at=None if res.is_error else self.clock.now())

    async def _finish(self, draft_id: str, status: str, result: dict[str, Any], *,
                      sent_at: datetime | None = None) -> None:
        """Record the outcome of the send this process ran. When the sweep already called
        it ``interrupted`` (the send outlived ``sending_stale``), the real outcome still
        wins: the ledger marker is ours, so nobody else can have sent it."""
        if await self.store.transition(draft_id, "sending", status, result=result,
                                       sent_at=sent_at):
            return
        if result.get("code") != "interrupted" and await self.store.settle_interrupted(
                draft_id, status, result, sent_at):
            log.warning("late send outcome recorded", extra={"fields": {
                "draft_id": draft_id, "status": status}})

    async def _preview_cut(self, row: DraftRow) -> bool:
        if row.preview_ct is None:
            return False
        try:
            pv = await self.sealers.for_key(row.key_id).open(row.preview_ct,
                                                             aad=self._aad(row.id))
        except SealError:
            return False  # the args will fail to open the same way, with a clear error
        return isinstance(pv, dict) and bool(pv.get("truncated"))

    async def reject(self, draft_id: str, *, via: str = "panel",
                     decided_by: str = "owner") -> None:
        """Reject without a factor (it never sends); ``via`` is what the audit shows."""
        await self.approve(draft_id, Approval(
            method="totp", decided_by=decided_by, decided_at=self.clock.now(),
            evidence={"via": via}, approve=False))

    async def reject_for_connection(self, connection_id: uuid.UUID) -> list[str]:
        """Close every pending draft of a revoked connection. Returns their ids."""
        out: list[str] = []
        now = self.clock.now()
        for row in await self.store.pending_of(connection_id):
            if await self.store.transition(row.id, "pending", "rejected",
                                           result=dict(REVOKED), decided_by="system",
                                           decided_at=now, approval_method="revoked"):
                out.append(row.id)
        return out

    @property
    def cli_ok(self) -> bool:
        return self.allow_cli

    def pending_result(self, draft: Draft) -> ToolResult:
        """Model-facing answer for a pending draft; names only a way that works here."""
        return pending_result(draft, cli=self.allow_cli)

    async def close(self) -> None:
        """Shutdown: sends still in flight are cancelled and stored as ``interrupted``."""
        tasks = list(self._sends)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---- OutboxAdmin: status, approve page, panel Inbox, CLI
    async def get(self, draft_id: str) -> Draft | None:
        row = await self.store.get(draft_id)
        return self._draft(row) if row else None

    async def connection_of(self, draft_id: str) -> uuid.UUID | None:
        """The client connection that created the draft (for non-owner status checks)."""
        row = await self.store.get(draft_id)
        return row.connection_id if row else None

    async def list(self, status: str | None = "pending", limit: int = 50) -> list[Draft]:
        drafts = [self._draft(r) for r in await self.store.list(status, limit)]
        # A row still ``pending`` in the table but past its expiry is not pending.
        return [d for d in drafts if status is None or d.status == status]

    async def preview(self, draft_id: str) -> dict[str, Any] | None:
        row = await self.store.get(draft_id)
        if row is None or row.preview_ct is None:
            return None
        try:
            out: dict[str, Any] = await self.sealers.for_key(row.key_id).open(
                row.preview_ct, aad=self._aad(draft_id))
        except SealError:
            return None
        return out

    # ---- expiry
    async def expire_due(self, now: datetime) -> Sequence[Draft]:
        return [self._draft(r) for r in await self.store.expire_due(now)]

    async def expiring(self, now: datetime, within_s: int) -> Sequence[Draft]:
        rows = await self.store.expiring(now, now + timedelta(seconds=within_s))
        return [self._draft(r) for r in rows]

    async def sweep(self, now: datetime | None = None) -> SweepReport:
        """One pass of the expiry job: expire what is due, close sends that lost their
        process, and tell the owner once per draft (ARCH §7.2 "draft expired unsent").
        Safe to run from several processes: every notice is claimed by compare-and-set."""
        now = now or self.clock.now()
        report = SweepReport()
        await self.store.expire_due(now)
        for row in await self.store.pending_revoked():
            if await self.store.transition(row.id, "pending", "rejected",
                                           result=dict(REVOKED), decided_by="system",
                                           decided_at=now, approval_method="revoked"):
                report.revoked.append(row.id)
        for row in await self.store.stale_sending(now - self.sending_stale):
            if await self.store.transition(row.id, "sending", "failed",
                                           result=dict(INTERRUPTED)):
                report.interrupted.append(row.id)
        soon = await self.store.expiring(now, now + self.expiring_notice)
        for row in soon:
            if await self.store.mark_notified(row.id, "expiring", now):
                report.expiring.append(row.id)
                await self._tell("draft.expiring", row, now)
        # Includes drafts that expired on a read path or in an earlier, interrupted pass.
        for row in await self.store.expired_unnotified():
            if await self.store.mark_notified(row.id, "expired", now):
                report.expired.append(row.id)
                await self._tell("draft.expired", row, now)
        await asyncio.to_thread(self.ledger.prune, now.timestamp())
        return report

    async def _tell(self, topic: Any, row: DraftRow, now: datetime) -> None:
        """Inbox notice + notify sinks. Core-written fields only: sinks get a title and a
        deep link from the notify service, the Inbox gets ids and the draft's own title."""
        inbox = self._inbox()
        if inbox is not None:
            try:
                await inbox.add(InboxItem(
                    id=inbox_notice_id(), kind="notice", topic=topic, status="pending",
                    created_at=now, principal_id=row.principal_id,
                    connection_id=row.connection_id,
                    body={"draft_id": row.id, "tool": row.exposed_name, "title": row.title,
                          "upstream_id": row.upstream_id,
                          "expires_at": row.expires_at.isoformat()},
                    dedupe_key=f"{topic}:{row.id}"))
            except Exception:
                log.warning("draft notice not filed", exc_info=True,
                            extra={"fields": {"draft_id": row.id, "topic": topic}})
        notifier = self._notifier()
        if notifier is not None:
            try:
                if topic == "draft.expiring":
                    await notifier.draft_expiring(row.id)
                else:
                    await notifier.draft_expired(row.id)
            except Exception:
                log.warning("draft notification failed", exc_info=True,
                            extra={"fields": {"draft_id": row.id, "topic": topic}})


def _file_mac(sealers: Sealers) -> Callable[[bytes], str]:
    def mac(data: bytes) -> str:
        file_sealer = sealers.for_key(FILE_KEY_ID)
        assert isinstance(file_sealer, FileSealer)
        return file_sealer.inner.mac(data)

    return mac
