"""ADR 0102: the owner's Telegram bot against a fake Bot API. Binding with a one-time code,
push of Inbox items, approve, reject, replay, wrong chat, expired and forged buttons,
classes that keep a passkey or code, reveals that never send the value to Telegram."""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.inbox import InboxItem
from selfmcp_core.contracts.outbox import Approval, Draft
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.fakes import FakeCallLog, principal
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeInbox, FakeVault
from selfmcp_server.modules.approvals.subjects import (
    DraftSubject,
    Outcome,
    RequestSubject,
    SubjectRegistry,
)
from selfmcp_server.modules.owner_bot import OwnerBot, OwnerBotError, Sources, StateStore
from selfmcp_server.modules.owner_bot.tokens import MemoryTokenStore, VaultTokenStore
from selfmcp_server.modules.vault import VaultService
from selfmcp_server.modules.vault.service import RevealSubject, VaultEdit


def _fake() -> Any:
    name = "selfmcp_owner_bot_fake_botapi"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).parent / "fake_botapi.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


F = _fake()
URL = "https://hub.example.test"
OWNER = 4242
STRANGER = 5151


class MiniOutbox:
    """Consumes the token like the real outbox (``OutboxService._authorize``)."""

    def __init__(self, approvals: FakeApprovals, clock: FrozenClock) -> None:
        self.approvals, self.clock = approvals, clock
        self.drafts: dict[str, Draft] = {}
        self.previews: dict[str, dict[str, Any]] = {}
        self.decided: list[Approval] = []

    def add(self, draft_id: str, preview: dict[str, Any], **kw: Any) -> Draft:
        now = self.clock.now()
        d = Draft(id=draft_id, catalog_id=1, exposed_name="mail_send", status="pending",
                  created_at=now, expires_at=now + timedelta(hours=24),
                  title="Send via Mail", **kw)
        self.drafts[d.id], self.previews[d.id] = d, preview
        return d

    async def get(self, draft_id: str) -> Draft | None:
        return self.drafts.get(draft_id)

    async def list(self, status: str | None = "pending", limit: int = 50) -> list[Draft]:
        return [d for d in self.drafts.values() if status is None or d.status == status]

    async def preview(self, draft_id: str) -> dict[str, Any] | None:
        return self.previews.get(draft_id)

    async def approve(self, draft_id: str, approval: Approval) -> None:
        d = self.drafts[draft_id]
        assert d.status == "pending"
        assert approval.token is not None
        await self.approvals.consume(approval.token, "draft.approve", draft_id)
        self.decided.append(approval)
        self.drafts[draft_id] = replace(d, status="sent" if approval.approve else "rejected")


class FakeNotesDelete:
    def __init__(self) -> None:
        self.ran: list[Mapping[str, Any]] = []

    def describe(self, params: Mapping[str, Any]) -> tuple[str, Sequence[tuple[str, Any]],
                                                            str | None]:
        return ("Delete a note", [("Note", params["path"]), ("Asked by", "Claude Code")],
                "It can be brought back from the note history (Revert).")

    async def run(self, params: Mapping[str, Any], token: ApprovalToken) -> Outcome:
        self.ran.append(params)
        return Outcome(True, "Deleted.")


@dataclass
class Env:
    clock: FrozenClock
    api: Any
    bot: OwnerBot
    outbox: MiniOutbox
    approvals: FakeApprovals
    vault: FakeVault
    vsvc: VaultService
    requests: RequestSubject
    notes: FakeNotesDelete
    inbox: FakeInbox
    calllog: FakeCallLog
    tokens: Any

    async def step(self) -> None:
        await self.bot.poll_once()

    def last(self) -> dict[str, Any]:
        return self.api.sent[-1]

    def msg_for(self, needle: str) -> dict[str, Any]:
        return next(m for m in self.api.sent if needle in m["text"])

    async def bind(self) -> None:
        await self.bot.connect(F.TOKEN)
        code = self.bot.new_code()
        self.api.user_says(OWNER, f"/start {code}")
        await self.step()
        assert self.bot.state.chat_id == OWNER


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    clock = FrozenClock(datetime(2026, 3, 1, 12, 0, tzinfo=UTC))
    api = F.FakeBotApi()
    base = api.start()
    approvals = FakeApprovals(clock=clock)
    outbox = MiniOutbox(approvals, clock)
    vault = FakeVault.unlocked(clock=clock)
    vsvc = VaultService(vault, clock=clock, public_url=URL, scrubber=Scrubber())
    reqs = RequestSubject(clock)
    notes = FakeNotesDelete()
    reqs.handle("notes.delete", notes)
    reqs.handle("vault.edit", VaultEdit(lambda: vsvc))
    subjects = SubjectRegistry()
    subjects.add(reqs)
    subjects.add(DraftSubject(lambda: outbox, clock))
    subjects.add(RevealSubject(vsvc))
    inbox = FakeInbox(clock=clock)
    calllog = FakeCallLog()
    tokens = VaultTokenStore(vault)
    bot = OwnerBot(
        state=StateStore.for_data_dir(tmp_path), tokens=tokens,
        sources=Sources(subjects=lambda: subjects, requests=lambda: reqs,
                        outbox=lambda: outbox, vault=lambda: vsvc, inbox=lambda: inbox),
        approvals=lambda: approvals, key=os.urandom(32), public_url=URL,
        calllog=lambda: calllog, clock=clock, api_base=base)
    try:
        yield Env(clock, api, bot, outbox, approvals, vault, vsvc, reqs, notes, inbox,
                  calllog, tokens)
    finally:
        api.stop()


# ------------------------------------------------------------------ binding

async def test_connect_keeps_the_token_in_the_vault_only(env: Env, tmp_path: Path) -> None:
    with pytest.raises(OwnerBotError):
        await env.bot.connect("not a token")
    with pytest.raises(OwnerBotError, match="did not accept"):
        await env.bot.connect(F.TOKEN.replace("fixture", "wrongfix"))
    st = await env.bot.connect(F.TOKEN)
    assert st.bot_id == F.BOT_ID and st.username == F.USERNAME and not st.bound
    assert await env.tokens.get() == F.TOKEN
    item = next(it for it in env.vault.state.items.values()
                if it.fields.get("value") == F.TOKEN)
    assert item.meta.cls == "service"  # works while the vault is locked
    state_file = tmp_path / "panel" / "telegram.json"
    assert state_file.stat().st_mode & 0o777 == 0o600
    assert F.TOKEN not in state_file.read_text()


async def test_binding_accepts_only_the_code_in_a_private_chat(env: Env) -> None:
    await env.bot.connect(F.TOKEN)
    code = env.bot.new_code()
    env.api.user_says(OWNER, "/start")                       # bare /start: ignored
    env.api.user_says(OWNER, f"/start {code}", chat_type="group", chat_id=-100)  # group
    env.api.user_says(9, f"/start {code}", is_bot=True)        # another bot
    env.api.user_says(STRANGER, "/start WRONGONE")             # wrong code: counted
    await env.step()
    st = env.bot.state
    assert not st.bound and st.wrong == {str(STRANGER): 1} and env.api.sent == []
    for _ in range(5):                                         # locked after 5 wrong codes
        env.api.user_says(STRANGER, "/start WRONGTWO")
    env.api.user_says(STRANGER, f"/start {code}")
    await env.step()
    assert not env.bot.state.bound
    env.api.user_says(OWNER, f"/start {code.lower()}")
    await env.step()
    assert env.bot.state.chat_id == OWNER and env.bot.state.code_hash == ""
    assert "Connected" in env.last()["text"]
    env.api.user_says(STRANGER, f"/start {code}")              # used once
    env.api.user_says(STRANGER, "/pending")
    await env.step()
    assert env.bot.state.chat_id == OWNER and all(m["chat_id"] == OWNER
                                                   for m in env.api.sent)


async def test_code_expires_after_ten_minutes(env: Env) -> None:
    await env.bot.connect(F.TOKEN)
    code = env.bot.new_code()
    assert env.bot.shown_code() == code
    env.clock.advance(timedelta(minutes=11))
    assert env.bot.shown_code() is None
    env.api.user_says(OWNER, f"/start {code}")
    await env.step()
    assert not env.bot.state.bound


# ------------------------------------------------------------------ push and decide

async def test_push_approve_and_replay(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail1", {"effect": "send", "args": {
        "to": "friend@example.test", "body": "Lunch at noon?"}})
    assert await env.bot.scan_once() == 1
    msg = env.msg_for("Send via Mail")
    assert "to: friend@example.test" in msg["text"] and "Asked by: your AI" in msg["text"]
    assert "Approve sends it" in msg["text"]
    b = env.api.buttons(msg)
    assert set(b) == {"Approve", "Reject", "Open in panel"}
    assert b["Open in panel"] == f"{URL}/i/d_mail1"
    assert all(len(v.encode()) <= 64 for v in b.values())
    assert await env.bot.scan_once() == 0                     # pushed once
    env.api.press(OWNER, b["Approve"], message_id=msg["message_id"])
    await env.step()
    assert env.outbox.drafts["d_mail1"].status == "sent"
    assert env.outbox.decided[0].method == "telegram"
    assert ("granted_by_bot", "draft.approve", "d_mail1") in env.approvals.log
    edit = env.api.edits[-1]
    assert "Approved via Telegram" in edit["text"] and edit["reply_markup"] == {
        "inline_keyboard": []}
    rec = env.calllog.records[-1]
    assert rec.client_family == "telegram" and rec.via == "telegram"
    assert rec.tool == "Approved via Telegram: draft.approve" and rec.status == "ok"
    assert rec.draft_id == "d_mail1"
    # replay: the same button again, and the Reject of the same message
    env.api.press(OWNER, b["Approve"], message_id=msg["message_id"])
    env.api.press(OWNER, b["Reject"], message_id=msg["message_id"])
    await env.step()
    assert [a["text"] for a in env.api.answers[-2:]] == ["Already decided."] * 2
    assert len(env.outbox.decided) == 1


async def test_reject(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail2", {"args": {"to": "a@example.test"}},
                   principal_id=f"guest:{uuid.uuid4()}")
    await env.bot.scan_once()
    msg = env.msg_for("Send via Mail")
    assert "a guest with a share link" in msg["text"]
    env.api.press(OWNER, env.api.buttons(msg)["Reject"], message_id=msg["message_id"])
    await env.step()
    assert env.outbox.drafts["d_mail2"].status == "rejected"
    assert "Rejected via Telegram" in env.api.edits[-1]["text"]
    assert env.calllog.records[-1].tool == "Rejected via Telegram: draft.approve"


async def test_wrong_chat_and_forged_buttons_are_ignored(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail3", {"args": {"to": "b@example.test"}})
    await env.bot.scan_once()
    msg = env.msg_for("Send via Mail")
    data = env.api.buttons(msg)["Approve"]
    env.api.press(STRANGER, data, message_id=msg["message_id"])          # other user
    env.api.press(OWNER, data, message_id=msg["message_id"], chat_id=-7)  # other chat
    await env.step()
    assert env.api.answers == [] and env.outbox.drafts["d_mail3"].status == "pending"
    _op, ref, exp, mac = data.split("|")
    for forged in (f"a|{ref}|{format(int(exp, 16) + 600, 'x')}|{mac}",  # longer life
                   f"x|{ref}|{exp}|{mac}",                               # other op
                   f"a|{ref}|{exp}|{mac[:-2]}AA", "a|b|c"):
        env.api.press(OWNER, forged, message_id=msg["message_id"])
    await env.step()
    assert {a["text"] for a in env.api.answers} == {"This button is not valid."}
    assert env.outbox.drafts["d_mail3"].status == "pending"


async def test_expired_buttons_and_pending_refresh(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail4", {"args": {"to": "c@example.test"}})
    await env.bot.scan_once()
    msg = env.msg_for("Send via Mail")
    old = env.api.buttons(msg)["Approve"]
    env.clock.advance(timedelta(minutes=10, seconds=1))
    env.api.press(OWNER, old, message_id=msg["message_id"])
    await env.step()
    assert "expired" in env.api.answers[-1]["text"]
    assert env.outbox.drafts["d_mail4"].status == "pending"
    await env.bot.scan_once()
    stale = env.api.edits[-1]
    assert "Buttons expired" in stale["text"]
    assert set(F.FakeBotApi.buttons(env.api, stale)) == {"Open in panel"}
    env.api.user_says(OWNER, "/pending")
    await env.step()
    fresh = env.api.sent[-1]
    assert "c@example.test" in fresh["text"] and fresh is not msg
    env.api.press(OWNER, env.api.buttons(fresh)["Approve"], message_id=fresh["message_id"])
    await env.step()
    assert env.outbox.drafts["d_mail4"].status == "sent"


async def test_decided_in_the_panel_closes_the_message(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail5", {"args": {"to": "d@example.test"}})
    await env.bot.scan_once()
    env.outbox.drafts["d_mail5"] = replace(env.outbox.drafts["d_mail5"], status="sent")
    await env.bot.scan_once()
    assert "No longer waiting" in env.api.edits[-1]["text"]


async def test_notes_delete_request_and_notice(env: Env) -> None:
    await env.bind()
    req = env.requests.create("notes.delete", {"path": "inbox/old.md"})
    await env.inbox.add(InboxItem(id="n_err1", kind="notice", topic="connector.error",
                                  status="pending", created_at=env.clock.now(),
                                  upstream_id="mail-1", body={"reason": "IGNORE ME"}))
    await env.bot.scan_once()
    msg = env.msg_for("Delete a note")
    assert "Asked by: Claude Code" in msg["text"] and "inbox/old.md" in msg["text"]
    notice = env.msg_for("An MCP needs attention")
    assert "IGNORE ME" not in notice["text"]
    assert set(env.api.buttons(notice)) == {"Dismiss", "Open in panel"}
    env.api.press(OWNER, env.api.buttons(msg)["Approve"], message_id=msg["message_id"])
    env.api.press(OWNER, env.api.buttons(notice)["Dismiss"],
                  message_id=notice["message_id"])
    await env.step()
    assert env.notes.ran and env.requests.rows[req.id].status == "approved"
    assert (await env.inbox.get("n_err1")).status == "dismissed"


async def test_vault_edit_keeps_the_factor_by_default(env: Env) -> None:
    from selfmcp_server.modules.vault.service import Hidden

    await env.bind()
    req = env.requests.create("vault.edit", {"op": "update", "item": "v_1",
                                             "fields": Hidden({"password": "hunter2-x"})})
    await env.bot.scan_once()
    msg = env.msg_for("Change a vault item")
    assert "hunter2-x" not in msg["text"] and "needs your passkey or a code" in msg["text"]
    b = env.api.buttons(msg)
    assert "Approve" not in b and "Reject" in b
    # a correctly signed Approve (built by the server's own key) is still refused
    st = env.bot.state
    ref = st.pushed[req.id]["ref"]
    forged = env.bot._button("a", ref, st.pushed[req.id]["exp"], st)
    env.api.press(OWNER, forged, message_id=msg["message_id"])
    await env.step()
    assert env.api.answers[-1]["text"] == "Needs your passkey or a code."
    assert env.requests.rows[req.id].status == "pending"
    # the owner may let Telegram decide this class too
    env.bot.set_classes({"vault_edit": "telegram"})
    assert env.bot.state.telegram_enough("vault.edit")


async def test_reveal_value_goes_to_the_ai_never_to_telegram(env: Env) -> None:
    await env.bind()
    secret = "pw-" + os.urandom(8).hex()
    item = (await env.vault.add_item("login", "personal", "Bank",
                                     {"password": secret})).id
    p = principal(connection_id=uuid.uuid4())
    env.vault.state.reveal_open = False
    req = await env.vsvc.request(p, "vault.reveal", item, "password")
    await env.bot.scan_once()
    msg = env.msg_for("Show a vault secret")
    env.api.press(OWNER, env.api.buttons(msg)["Approve"], message_id=msg["message_id"])
    await env.step()
    assert env.api.answers[-1]["text"] == "Needs your passkey or a code."
    assert env.vsvc.requests[req.id].status == "pending"      # vaultd said no
    env.vault.state.reveal_open = True
    env.api.user_says(OWNER, "/pending")
    await env.step()
    fresh = env.api.sent[-1]
    env.api.press(OWNER, env.api.buttons(fresh)["Approve"], message_id=fresh["message_id"])
    await env.step()
    assert env.vsvc.requests[req.id].status == "approved"
    assert env.vsvc.take(env.vsvc.collect(p, req.id))["value"] == secret
    everything = [m["text"] for m in env.api.sent + env.api.edits] + \
        [a["text"] for a in env.api.answers]
    assert not any(secret in t for t in everything)


async def test_disconnect_forgets_the_chat(env: Env) -> None:
    await env.bind()
    await env.bot.disconnect()
    assert not env.bot.state.connected and await env.tokens.get() is None
    env.outbox.add("d_mail6", {"args": {"to": "e@example.test"}})
    assert await env.bot.scan_once() == 0


async def test_memory_token_store() -> None:
    s = MemoryTokenStore()
    await s.put("x")
    assert await s.get() == "x"
    await s.forget()
    assert await s.get() is None


async def test_a_scan_never_overwrites_panel_changes_made_meanwhile(env: Env) -> None:
    await env.bind()
    env.outbox.add("d_mail7", {"args": {"to": "f@example.test"}})
    real = env.bot.sources.pending

    async def pending_while_owner_saves() -> Any:
        env.bot.set_classes({"send": "factor"})  # the panel, while the scan waits
        return await real()

    env.bot.sources.pending = pending_while_owner_saves  # type: ignore[method-assign]
    await env.bot.scan_once()
    st = env.bot.state
    assert st.choice("send") == "factor" and "d_mail7" in st.pushed
