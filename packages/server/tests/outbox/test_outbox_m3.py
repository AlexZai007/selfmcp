"""Real outbox (PLAN M3 WS-Gateway): human factor, sealing, idempotency, expiry notices.

Service-level tests on in-memory stores with the M3 fakes; time moves by a frozen clock.
"""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import Approval, ToolResult
from selfmcp_core.contracts.approvals import (
    ApprovalMismatch,
    ApprovalRejected,
    ApprovalUsed,
    ChallengeExpired,
)
from selfmcp_core.contracts.outbox import OutboxAdmin
from selfmcp_core.testing.fakes import (
    FakeCatalogStore,
    call_context,
    principal,
    tool_def,
)
from selfmcp_core.testing.m3_fakes import (
    FakeApprovals,
    FakeAuthenticator,
    FakeInbox,
    FakeVault,
)
from selfmcp_server.gateway.upstream_remote import UpstreamError
from selfmcp_server.modules.outbox.crypto import (
    FILE_KEY_ID,
    VAULT_KEY_ID,
    FileSealer,
    Sealer,
    Sealers,
    VaultSealer,
)
from selfmcp_server.modules.outbox.ledger import FileLedger
from selfmcp_server.modules.outbox.service import (
    ApprovalRequired,
    DraftExpired,
    DraftNotPending,
    OutboxError,
    OutboxService,
    pending_text,
)
from selfmcp_server.modules.outbox.store import MemoryDraftStore

pytestmark = [pytest.mark.m3]


class Executor:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail: Exception | None = None
        self.seen: list[dict[str, Any]] = []

    async def execute_draft(self, exposed_name, args, connection_id, *, catalog_id=None,
                            def_hash=None) -> ToolResult:
        self.seen.append({"name": exposed_name, "catalog_id": catalog_id,
                          "def_hash": def_hash})
        if self.fail is not None:
            raise self.fail
        self.sent.append(args)
        return ToolResult.text("delivered")


class Notifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def draft_expiring(self, draft_id: str) -> None:
        self.calls.append(("expiring", draft_id))

    async def draft_expired(self, draft_id: str) -> None:
        self.calls.append(("expired", draft_id))


class Rig:
    def __init__(self, *, allow_cli: bool = False, vault: FakeVault | None = None,
                 ledger: Any = None, approvals: bool = True) -> None:
        self.clock = FrozenClock()
        self.passkey = FakeAuthenticator()
        self.approvals = FakeApprovals(clock=self.clock, passkeys=[self.passkey],
                                       totp_secret="fake-totp-" + secrets.token_hex(4))
        self.inbox = FakeInbox(clock=self.clock)
        self.notifier = Notifier()
        self.executor = Executor()
        self.store = MemoryDraftStore()
        file_sealer = FileSealer(Sealer(secrets.token_bytes(32)))
        vault_sealer = VaultSealer(lambda: vault)
        sealers = Sealers(lambda: vault_sealer if vault is not None else file_sealer,
                          {FILE_KEY_ID: file_sealer, VAULT_KEY_ID: vault_sealer})
        self.svc = OutboxService(
            self.store, sealers, executor=lambda: self.executor, clock=self.clock,
            approvals=lambda: self.approvals if approvals else None, allow_cli=allow_cli,
            approve_base_url=lambda: "https://hub.example", ledger=ledger,
            notifier=lambda: self.notifier, inbox=lambda: self.inbox)
        self.catalog = FakeCatalogStore()
        self.entry = self.catalog.add_entry("msg", tool_def("send", effect="send"))
        self.ctx = call_context(principal())

    async def draft(self, args: dict[str, Any] | None = None, **kw: Any):
        return await self.svc.create_draft(self.entry, args or {"to": "a", "text": "hi"},
                                           self.ctx, **kw)

    async def passkey_approval(self, draft_id: str, *, approve: bool = True) -> Approval:
        token = await self.approvals.approve("draft.approve", draft_id, self.passkey)
        return Approval.from_token(token, approve=approve)


def test_service_is_an_outbox_admin() -> None:
    svc: OutboxAdmin = Rig().svc  # proven by mypy; here: the methods exist
    for name in ("create_draft", "approve", "get", "list", "preview", "expire_due",
                 "expiring"):
        assert callable(getattr(svc, name))


# ---------------------------------------------------------------- the human factor

async def test_passkey_approval_sends_once_and_records_the_factor() -> None:
    r = Rig()
    d = await r.draft()
    assert d.approve_url == f"https://hub.example/i/{d.id}"
    assert d.approve_url in pending_text(d) and "NOT SENT YET" in pending_text(d)
    approval = await r.passkey_approval(d.id)
    await r.svc.approve(d.id, approval)
    assert r.executor.sent == [{"to": "a", "text": "hi"}]
    row = r.store.rows[d.id]
    assert row.status == "sent" and row.approval_method == "passkey"
    assert row.approval_id == approval.token.challenge_id and row.attempts == 1
    assert row.sent_at is not None
    assert (await r.svc.get(d.id)).approve_url is None  # nothing left to approve
    with pytest.raises(DraftNotPending):
        await r.svc.approve(d.id, approval)
    assert len(r.executor.sent) == 1


async def test_totp_approval_sends() -> None:
    from selfmcp_core.contracts.approvals import TotpProof
    from selfmcp_core.testing.m3_fakes import fake_totp

    r = Rig()
    d = await r.draft()
    ch = await r.approvals.challenge("draft.approve", d.id)
    token = await r.approvals.verify(
        ch.id, TotpProof(fake_totp(r.approvals.totp_secret, r.clock.now())))
    await r.svc.approve(d.id, Approval.from_token(token))
    assert len(r.executor.sent) == 1 and r.store.rows[d.id].approval_method == "totp"


async def test_token_for_another_draft_or_action_cannot_approve() -> None:
    r = Rig()
    a, b = await r.draft({"text": "one"}), await r.draft({"text": "two"})
    for_a = await r.passkey_approval(a.id)
    with pytest.raises(ApprovalRequired):
        await r.svc.approve(b.id, for_a)
    install = await r.approvals.approve("connector.install", b.id, r.passkey)
    with pytest.raises(ValueError, match="not a draft approval"):
        Approval.from_token(install)
    forged = Approval(method="passkey", decided_by="owner", decided_at=r.clock.now(),
                      token=install)
    with pytest.raises(ApprovalRequired):
        await r.svc.approve(b.id, forged)
    assert r.executor.sent == [] and r.store.rows[b.id].status == "pending"
    await r.svc.approve(a.id, for_a)  # the right token still works for its own draft
    assert r.executor.sent == [{"text": "one"}]


async def test_one_token_approves_one_draft_once() -> None:
    """A replayed token after a database restore (draft pending again) is refused by the
    approvals service, before anything is sent."""
    r = Rig()
    d = await r.draft()
    approval = await r.passkey_approval(d.id)
    await r.svc.approve(d.id, approval)
    r.store.rows[d.id].status = "pending"
    with pytest.raises(ApprovalUsed):
        await r.svc.approve(d.id, approval)
    assert len(r.executor.sent) == 1


async def test_no_factor_no_send() -> None:
    """ARCH §7.1: nothing a model, a sink button or a logged-in panel click can produce
    approves a draft. Without a token: refused; a claim of a passkey without proof: refused;
    an assertion without user verification never becomes a token."""
    r = Rig()
    d = await r.draft()
    now = r.clock.now()
    for approval in (Approval("cli", "owner-cli", now),
                     Approval("passkey", "owner", now),
                     Approval("totp", "notify-sink", now, evidence={"button": "approve"})):
        with pytest.raises(ApprovalRequired):
            await r.svc.approve(d.id, approval)
    ch = await r.approvals.challenge("draft.approve", d.id)
    with pytest.raises(ApprovalRejected):
        await r.approvals.verify(ch.id, r.passkey.sign(ch, uv=False))
    stranger = FakeAuthenticator()
    with pytest.raises(ApprovalRejected):
        await r.approvals.verify(ch.id, stranger.sign(ch))
    assert r.executor.sent == [] and r.store.rows[d.id].status == "pending"


async def test_expired_token_is_refused() -> None:
    r = Rig()
    d = await r.draft()
    approval = await r.passkey_approval(d.id)
    r.clock.advance(timedelta(seconds=61))
    with pytest.raises(ChallengeExpired):
        await r.svc.approve(d.id, approval)
    assert r.executor.sent == []


async def test_token_without_an_approvals_service_is_refused() -> None:
    r = Rig(approvals=False)
    d = await r.draft()
    with pytest.raises(ApprovalRequired):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.sent == []


async def test_cli_approval_only_where_allowed() -> None:
    r = Rig(allow_cli=True)
    d = await r.draft()
    await r.svc.approve(d.id, Approval("cli", "owner-cli", r.clock.now()))
    assert len(r.executor.sent) == 1 and r.store.rows[d.id].approval_method == "cli"


async def test_reject_needs_no_factor_and_never_sends() -> None:
    r = Rig()
    d = await r.draft()
    await r.svc.approve(d.id, Approval("cli", "panel", r.clock.now(), approve=False))
    assert r.store.rows[d.id].status == "rejected" and r.executor.sent == []
    with pytest.raises(DraftNotPending):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))


async def test_vault_approvals_are_not_draft_approvals() -> None:
    r = Rig()
    d = await r.draft()
    reveal = await r.approvals.approve("vault.reveal", d.id, r.passkey)
    with pytest.raises((ApprovalRequired, ApprovalMismatch)):
        await r.svc.approve(d.id, Approval("passkey", "owner", r.clock.now(), token=reveal))
    assert r.executor.sent == []


# ---------------------------------------------------------------- at rest

async def test_args_and_preview_are_sealed_and_scrubbed() -> None:
    from selfmcp_core.scrub import Scrubber

    marker = "body-" + uuid.uuid4().hex
    planted = "tok-" + secrets.token_urlsafe(18)
    r = Rig()
    r.svc.scrubber = Scrubber([planted])
    d = await r.draft({"to": "a", "text": marker, "note": planted,
                       "key": {"$secret": "msg/token"}})
    row = r.store.rows[d.id]
    blob = row.args_ct + (row.preview_ct or b"")
    assert marker.encode() not in blob and planted.encode() not in blob
    assert row.key_id == FILE_KEY_ID and row.title == "Send via msg"
    assert marker not in row.idempotency_key and marker not in (row.title or "")
    preview = await r.svc.preview(d.id)
    assert preview["tool"] == "msg__send" and marker in preview["args"]
    assert planted not in json.dumps(preview)
    assert '"$secret": "msg/token"' in preview["args"]  # the ref, never the value
    # sealed to its own draft: moving a blob to another row does not open
    other = await r.draft({"text": "other"})
    r.store.rows[other.id].preview_ct = row.preview_ct
    assert await r.svc.preview(other.id) is None
    await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.sent[0]["key"] == {"$secret": "msg/token"}


async def test_sealed_by_vaultd_and_sent_while_the_vault_is_locked() -> None:
    vault = FakeVault.unlocked()
    r = Rig(vault=vault)
    d = await r.draft({"text": "kept"})
    row = r.store.rows[d.id]
    assert row.key_id == VAULT_KEY_ID and b"kept" not in row.args_ct
    await vault.lock()
    assert (await vault.status()).locked
    assert (await r.svc.preview(d.id))["args"] == '{"text": "kept"}'
    await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.sent == [{"text": "kept"}]


async def test_worker_role_may_seal_and_open_drafts() -> None:
    vault = FakeVault.unlocked()
    r = Rig(vault=vault.as_role("worker"))
    d = await r.draft({"text": "by worker"})
    await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.sent == [{"text": "by worker"}]


async def test_rows_open_with_the_source_that_sealed_them() -> None:
    """Switching the key source never strands pending drafts; an unknown source fails
    closed and is recorded."""
    vault = FakeVault.unlocked()
    r = Rig(vault=vault)
    d = await r.draft()
    r.store.rows[d.id].key_id = "gone-hsm"
    assert await r.svc.preview(d.id) is None
    with pytest.raises(Exception, match="unknown key source"):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    row = r.store.rows[d.id]
    assert row.status == "failed" and row.result["code"] == "key_unavailable"
    assert r.executor.sent == []


# ---------------------------------------------------------------- idempotency

async def test_repeated_call_returns_the_pending_draft() -> None:
    r = Rig()
    a = await r.draft({"to": "a", "text": "hi"})
    b = await r.draft({"text": "hi", "to": "a"})  # same call, other key order
    assert a.id == b.id and len(r.store.rows) == 1
    assert (await r.draft({"to": "a", "text": "hi!"})).id != a.id
    other = call_context(principal())  # another connection: its own draft
    assert (await r.svc.create_draft(r.entry, {"to": "a", "text": "hi"}, other)).id != a.id
    assert (await r.draft({"to": "a", "text": "hi"}, tainted=True)).id != a.id
    await r.svc.approve(a.id, await r.passkey_approval(a.id))
    again = await r.draft({"to": "a", "text": "hi"})  # sent: saying it again is a new draft
    assert again.id != a.id and len(r.executor.sent) == 1
    r.clock.advance(timedelta(hours=25))  # an expired draft is not handed back either
    assert (await r.draft({"to": "a", "text": "hi"})).id != again.id


async def test_ledger_stops_a_second_send_after_a_database_restore(tmp_path) -> None:
    r = Rig(ledger=FileLedger(tmp_path / "sent"))
    d = await r.draft()
    await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert len(r.executor.sent) == 1
    # snapshot restored: the row is pending again, the ledger (outside Postgres) remembers
    row = r.store.rows[d.id]
    row.status, row.result, row.sent_at = "pending", None, None
    again = Rig(ledger=FileLedger(tmp_path / "sent"))  # a new process
    again.store.rows[d.id] = row
    with pytest.raises(OutboxError, match="not sent again"):
        await again.svc.approve(d.id, await again.passkey_approval(d.id))
    assert again.executor.sent == []
    assert row.status == "failed" and row.result["code"] == "already_attempted"


def test_file_ledger_claims_once_and_prunes(tmp_path) -> None:
    ledger = FileLedger(tmp_path / "sent", keep_s=100)
    assert ledger.claim("k1") and not ledger.claim("k1") and ledger.claim("k2")
    assert not FileLedger(tmp_path / "sent").claim("k1")
    import time

    assert ledger.prune(time.time() + 50) == 0
    assert ledger.prune(time.time() + 500) == 2 and ledger.claim("k1")


async def test_changed_definition_or_failed_send_is_recorded_not_retried() -> None:
    r = Rig()
    d = await r.draft()
    r.executor.fail = UpstreamError("upstream said no")
    with pytest.raises(UpstreamError):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.seen[0]["def_hash"] == r.entry.def_hash
    row = r.store.rows[d.id]
    assert row.status == "failed" and "upstream said no" in row.result["error"]
    r.executor.fail = None
    with pytest.raises(DraftNotPending):  # a failed send is never re-run by approving again
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.executor.sent == []


# ---------------------------------------------------------------- expiry

async def test_expiry_notices_once_each_and_no_send_after_expiry() -> None:
    r = Rig()
    d = await r.draft()
    keep = await r.draft({"text": "approved in time"})
    await r.svc.approve(keep.id, await r.passkey_approval(keep.id))

    assert (await r.svc.sweep()).expiring == []  # 24 h left
    r.clock.advance(timedelta(hours=23, minutes=10))
    assert [x.id for x in await r.svc.expiring(r.clock.now(), 3600)] == [d.id]
    rep = await r.svc.sweep()
    assert rep.expiring == [d.id] and rep.expired == []
    assert (await r.svc.sweep()).expiring == []  # reminded once
    assert (await r.svc.get(d.id)).expiring_notified
    assert await r.svc.expiring(r.clock.now(), 3600) == []

    r.clock.advance(timedelta(hours=1))
    rep = await r.svc.sweep()
    assert rep.expired == [d.id] and (await r.svc.sweep()).expired == []
    assert r.notifier.calls == [("expiring", d.id), ("expired", d.id)]
    got = await r.svc.get(d.id)
    assert got.status == "expired" and got.expired_notified
    notices = await r.inbox.list(kinds=["notice"])
    assert sorted(n.topic for n in notices) == ["draft.expired", "draft.expiring"]
    body = next(n for n in notices if n.topic == "draft.expired").body
    assert body["draft_id"] == d.id and body["title"] == "Send via msg"
    assert "hi" not in json.dumps(dict(body))  # ids and core-written text only
    with pytest.raises(DraftNotPending):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert len(r.executor.sent) == 1 and await r.svc.list("pending") == []


async def test_draft_found_expired_on_approve_is_still_announced() -> None:
    r = Rig()
    d = await r.draft()
    r.clock.advance(timedelta(hours=24, seconds=1))
    assert (await r.svc.get(d.id)).status == "expired"  # read path, row still pending
    with pytest.raises(DraftExpired):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert (await r.svc.sweep()).expired == [d.id]
    assert ("expired", d.id) in r.notifier.calls and r.executor.sent == []


async def test_expire_due_returns_what_it_expired() -> None:
    r = Rig()
    d = await r.draft()
    assert await r.svc.expire_due(r.clock.now()) == []
    r.clock.advance(timedelta(hours=25))
    assert [x.id for x in await r.svc.expire_due(r.clock.now())] == [d.id]
    assert await r.svc.expire_due(r.clock.now()) == []


async def test_failing_sink_or_inbox_does_not_stop_the_sweep() -> None:
    r = Rig()

    async def boom(*a: Any, **kw: Any) -> None:
        raise RuntimeError("sink down")

    r.notifier.draft_expired = boom  # type: ignore[method-assign]
    r.inbox.add = boom  # type: ignore[method-assign]
    d = await r.draft()
    r.clock.advance(timedelta(hours=25))
    assert (await r.svc.sweep()).expired == [d.id]
    assert r.store.rows[d.id].status == "expired"


async def test_sweep_closes_a_send_that_lost_its_process() -> None:
    r = Rig()
    d = await r.draft()
    row = r.store.rows[d.id]
    row.status, row.sending_at = "sending", r.clock.now()
    assert (await r.svc.sweep()).interrupted == []
    r.clock.advance(timedelta(minutes=17))
    assert (await r.svc.get(d.id)).status == "failed"
    assert (await r.svc.sweep()).interrupted == [d.id]
    assert row.status == "failed" and row.result["code"] == "interrupted"


async def test_tainted_draft_wording() -> None:
    r = Rig()
    held = r.catalog.add_entry("files", tool_def("write", effect="write"))
    d = await r.svc.create_draft(held, {"path": "x"}, r.ctx, tainted=True,
                                 instance_title="Files (work)")
    assert d.tainted and d.title == "Confirm a call to Files (work)"
    assert pending_text(d).startswith("NOT DONE YET")
    assert (await r.svc.preview(d.id))["tainted"] is True
    # a send made while the session is tainted stays a send; the flag feeds the warning
    s = await r.draft({"to": "a"}, tainted=True, instance_title="Mail")
    assert s.tainted and s.title == "Send via Mail"
    assert pending_text(s).startswith("NOT SENT YET")


# ------------------------------------------------------------------ critic fixes (ADR 0041)

async def test_preview_holds_every_argument_and_flags_what_is_hidden() -> None:
    """The owner approves what the preview shows: text far past the old 600-character cut
    is there in full, and a value the scrubber hid is flagged."""
    r = Rig()
    tail = "PAYLOAD-" + uuid.uuid4().hex
    d = await r.draft({"to": "a", "text": "x" * 5000 + tail})
    pv = await r.svc.preview(d.id)
    assert tail in pv["args"] and pv["truncated"] is False and pv["hidden_chars"] == 0
    assert pv["redacted"] is False
    planted = "sk-" + secrets.token_hex(24)  # secret-shaped, built at run time
    d2 = await r.draft({"to": "a", "text": f"key {planted}"})
    pv2 = await r.svc.preview(d2.id)
    assert planted not in pv2["args"] and pv2["redacted"] is True


async def test_draft_longer_than_the_preview_cannot_be_approved() -> None:
    r = Rig()
    r.svc.preview_chars = 200
    d = await r.draft({"to": "a", "text": "y" * 500 + " hidden tail"})
    pv = await r.svc.preview(d.id)
    assert pv["truncated"] is True and pv["hidden_chars"] > 300
    with pytest.raises(OutboxError) as exc:
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert exc.value.code == "preview_incomplete"
    assert r.executor.sent == [] and r.store.rows[d.id].status == "pending"
    await r.svc.reject(d.id, via="panel")
    assert r.store.rows[d.id].status == "rejected"


async def test_reject_records_the_factor_only_when_one_was_presented() -> None:
    r = Rig()
    d = await r.draft()
    # a panel reject that claims the session's factor, with no token
    await r.svc.approve(d.id, Approval("passkey", "owner", r.clock.now(),
                                       evidence={"via": "panel"}, approve=False))
    assert r.store.rows[d.id].approval_method == "panel"
    d2 = await r.draft({"to": "b"})
    await r.svc.reject(d2.id, via="panel")
    assert r.store.rows[d2.id].approval_method == "panel"
    d3 = await r.draft({"to": "c"})
    await r.svc.approve(d3.id, await r.passkey_approval(d3.id, approve=False))
    assert r.store.rows[d3.id].approval_method == "passkey"
    assert r.executor.sent == []


async def test_drafts_of_a_revoked_connection_never_go_out() -> None:
    r = Rig()
    d = await r.draft()
    other = await r.draft({"to": "z"})
    r.store.revoked.add(r.ctx.principal.connection_id)
    with pytest.raises(OutboxError) as exc:
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert exc.value.code == "connection_revoked" and r.executor.sent == []
    row = r.store.rows[d.id]
    assert row.status == "rejected" and row.result["code"] == "connection_revoked"
    assert (await r.svc.sweep()).revoked == [other.id]  # the sweep closes the rest
    assert r.store.rows[other.id].status == "rejected"
    r2 = Rig()
    d2 = await r2.draft()
    assert await r2.svc.reject_for_connection(r2.ctx.principal.connection_id) == [d2.id]


async def test_send_has_a_hard_timeout_shorter_than_the_stale_limit() -> None:
    import asyncio

    r = Rig()
    assert r.svc.send_timeout < r.svc.sending_stale

    async def hang(*a: Any, **kw: Any) -> ToolResult:
        await asyncio.Event().wait()
        return ToolResult.text("never")

    r.executor.execute_draft = hang  # type: ignore[method-assign]
    r.svc.send_timeout = timedelta(seconds=0.05)
    d = await r.draft()
    with pytest.raises(OutboxError):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    row = r.store.rows[d.id]
    assert row.status == "failed" and row.result["code"] == "interrupted"


async def test_late_success_overrides_the_sweep_verdict() -> None:
    """The sweep called a slow send interrupted; the send then succeeded. The row says
    sent, so nobody is told to send it again."""
    import asyncio

    r = Rig()
    gate = asyncio.Event()

    async def slow(name: str, args: dict[str, Any], *a: Any, **kw: Any) -> ToolResult:
        await gate.wait()
        return ToolResult.text("delivered")

    r.executor.execute_draft = slow  # type: ignore[method-assign]
    d = await r.draft()
    task = asyncio.ensure_future(r.svc.approve(d.id, await r.passkey_approval(d.id)))
    await asyncio.sleep(0.02)
    r.clock.advance(timedelta(minutes=30))
    assert (await r.svc.sweep()).interrupted == [d.id]
    assert r.store.rows[d.id].result["code"] == "interrupted"
    gate.set()
    await task
    row = r.store.rows[d.id]
    assert row.status == "sent" and row.sent_at is not None
    assert row.result["content"][0]["text"] == "delivered"


async def test_refusal_before_the_upstream_frees_the_ledger_and_a_locked_vault_retries(
        tmp_path) -> None:
    from selfmcp_core.contracts import VaultLocked

    ledger = FileLedger(tmp_path / "sent")
    r = Rig(ledger=ledger)
    d = await r.draft()
    locked = VaultLocked("vault is locked")
    locked.nothing_sent, locked.retryable = True, True  # as the dispatcher marks it
    r.executor.fail = locked
    with pytest.raises(VaultLocked):
        await r.svc.approve(d.id, await r.passkey_approval(d.id))
    row = r.store.rows[d.id]
    assert row.status == "pending" and row.result["code"] == "vault_locked"
    r.executor.fail = None  # the owner unlocked: a new approval sends it
    await r.svc.approve(d.id, await r.passkey_approval(d.id))
    assert r.store.rows[d.id].status == "sent" and len(r.executor.sent) == 1
    # a failure after the upstream was reached keeps its marker: never sent twice
    d2 = await r.draft({"to": "b"})
    r.executor.fail = UpstreamError("boom")
    with pytest.raises(UpstreamError):
        await r.svc.approve(d2.id, await r.passkey_approval(d2.id))
    assert r.store.rows[d2.id].status == "failed"
    assert ledger.claim(r.store.rows[d2.id].idempotency_key) is False


async def test_pending_text_never_names_a_way_that_is_refused() -> None:
    r = Rig()  # approve link available
    d = await r.draft()
    assert "/i/" + d.id in r.svc.pending_result(d).content[0]["text"]
    no_page = OutboxService(MemoryDraftStore(), Sealer(secrets.token_bytes(32)),
                            executor=lambda: None, allow_cli=False)
    d2 = await no_page.create_draft(r.entry, {"to": "a"}, r.ctx)
    res = no_page.pending_result(d2)
    text = res.content[0]["text"]
    assert "selfmcp outbox approve" not in text and "not available" in text
    assert res.structured["approvable"] is False
    dev = OutboxService(MemoryDraftStore(), Sealer(secrets.token_bytes(32)),
                        executor=lambda: None, allow_cli=True)
    d3 = await dev.create_draft(r.entry, {"to": "a"}, r.ctx)
    assert f"selfmcp outbox approve {d3.id}" in dev.pending_result(d3).content[0]["text"]


def test_cli_approval_outside_dev_asks_for_an_authenticator_code(tmp_path, monkeypatch) -> None:
    """No env switch stands in for the owner: in the prod profile ``selfmcp outbox
    approve`` goes through the approvals service with a typed TOTP code."""
    import asyncio

    from typer.testing import CliRunner

    from selfmcp_core.settings import Settings
    from selfmcp_core.testing.m3_fakes import fake_totp
    from selfmcp_server.app import build_context
    from selfmcp_server.modules.outbox.cli import build

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    monkeypatch.setenv("SELFMCP_OUTBOX_ALLOW_CLI", "1")  # ignored in prod
    seed = "fake-totp-" + secrets.token_hex(4)
    approvals = FakeApprovals(totp_secret=seed)
    catalog = FakeCatalogStore()
    entry = catalog.add_entry("msg", tool_def("send", effect="send"))
    ctx = build_context(
        Settings(env="prod", use_fakes=False, data_dir=tmp_path / "data", log_json=False,
                 public_url="https://hub.example"),
        modules=["selfmcp_server.modules.outbox"],
        services={"catalog": catalog, "approvals": approvals})
    svc = ctx.services.outbox
    assert svc.allow_cli is False
    executor = Executor()
    svc._executor = lambda: executor
    d = asyncio.run(svc.create_draft(entry, {"to": "a"}, call_context(principal())))
    cli = build(ctx)

    r = CliRunner().invoke(cli, ["approve", d.id], input="000000\n")
    assert r.exit_code == 1 and executor.sent == []
    assert svc.store.rows[d.id].status == "pending"
    code = fake_totp(seed, approvals.clock.now())
    r = CliRunner().invoke(cli, ["approve", d.id], input=code + "\n")
    assert r.exit_code == 0, r.output
    assert executor.sent == [{"to": "a"}]
    row = svc.store.rows[d.id]
    assert row.status == "sent" and row.approval_method == "totp"
    # no approvals service: refused outright, no prompt
    svc._approvals = lambda: None
    d2 = asyncio.run(svc.create_draft(entry, {"to": "b"}, call_context(principal())))
    r = CliRunner().invoke(cli, ["approve", d2.id])
    assert r.exit_code == 1 and len(executor.sent) == 1


async def test_approve_page_marks_what_it_does_not_show() -> None:
    """Through the approve-page subject: a long argument is clipped with the whole value
    behind an expander (ADR 0051), the recipient stays visible, and a hidden secret-shaped
    value is announced."""
    from selfmcp_server.modules.approvals.subjects import (
        CUT_WARNING,
        REDACTED_WARNING,
        TAINTED_WARNING,
        DraftSubject,
    )

    r = Rig()
    subject = DraftSubject(lambda: r.svc, r.clock)
    planted = "sk-" + secrets.token_hex(24)
    d = await r.draft({"to": "boss@example.test", "text": "hello " * 300 + planted},
                      tainted=True)
    page = await subject.load(d.id)
    args = {a.name: a for a in page.args}
    assert args["arg: to"].shown == "boss@example.test" and page.args[0].name == "arg: to"
    text = args["arg: text"]
    assert text.shown.endswith("…") and text.full is not None and text.size == len(text.full)
    assert planted not in str(page.args) and planted not in str(page.summary)
    assert REDACTED_WARNING in page.warning and TAINTED_WARNING in page.warning
    assert CUT_WARNING not in page.warning  # the stored preview itself is complete
    plain = await subject.load((await r.draft({"to": "a", "text": "hi"})).id)
    assert plain.warning is None


async def test_a_token_offered_for_a_draft_is_dead_whatever_the_outcome() -> None:
    """A caller that hands over a verified token and gets a refusal back (here: the
    connection was revoked) cannot be left holding a live one."""
    r = Rig()
    d = await r.draft()
    approval = await r.passkey_approval(d.id)
    r.store.revoked.add(r.ctx.principal.connection_id)
    with pytest.raises(OutboxError):
        await r.svc.approve(d.id, approval)
    with pytest.raises(ApprovalUsed):
        await r.approvals.consume(approval.token, "draft.approve", d.id)
