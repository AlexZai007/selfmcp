"""Relay of a connector's question to the calling AI client through the provider contract
(``ToolResult.input_required`` / ``CallContext.input_response``), the failure-after-question
path and the "new Inbox question" hook (PLAN M3 "Carried from M2b", ADR 0044)."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.tools import InputResponse, ToolResult
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_server.gateway import elicit_relay as er
from selfmcp_server.gateway.elicit_relay import (
    ElicitRelay,
    MemoryElicitStore,
    NewQuestion,
    OwnerSession,
    RelayStateRejected,
    background_on_new,
    drain_notices,
    to_input_required,
)

pytestmark = [pytest.mark.m3, pytest.mark.gateway]

CLI = OwnerSession("cli")
FORM = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
QUESTION = {"mode": "form", "message": "Which folder should be searched?",
            "requestedSchema": FORM}
OTHER = {"mode": "form", "message": "How many results?", "requestedSchema": {
    "type": "object", "properties": {"limit": {"type": "integer"}}}}
OWNER = principal(connection_id=uuid.uuid4())
ARGS = {"query": "invoices"}


@dataclass
class Inst:
    id: str = "u_mail"
    title: str = "Work mail"
    trust: str = "curated"


class Signer:
    """Any signer will do here: the binding checks sit in the relay."""

    def __init__(self) -> None:
        self.issued: dict[str, dict[str, Any]] = {}

    def sign(self, payload: dict[str, Any]) -> str:
        blob = "st_" + uuid.uuid4().hex
        self.issued[blob] = dict(payload)
        return blob

    def unsign(self, blob: str) -> dict[str, Any] | None:
        return self.issued.get(blob)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def relay(clock: FrozenClock) -> ElicitRelay:
    return ElicitRelay(MemoryElicitStore(), clock=clock, signer=Signer(),
                       server_hosts=["hub.example.test"])


def sess(relay: ElicitRelay, inst: Any = None, *, p: Any = OWNER, can_elicit: bool = True,
         answer: InputResponse | None = None) -> Any:
    ctx = call_context(p, call_id="c1")
    ctx.can_elicit, ctx.input_response = can_elicit, answer
    return relay.session(inst or Inst(), "search", ARGS, ctx)


async def _asked(relay: ElicitRelay, inst: Any = None, **kw: Any) -> ToolResult:
    s = sess(relay, inst, **kw)
    assert (await s.on_elicit(QUESTION))["action"] == "cancel"
    out = await s.finish(ToolResult.text("upstream text after cancel", is_error=True))
    assert isinstance(out, ToolResult)
    return out


async def test_finish_carries_the_question_only_under_the_relay_policy(
        relay: ElicitRelay) -> None:
    inst = Inst()
    out = await _asked(relay, inst)  # toggle off
    assert out.input_required is None and out.structured is not None
    assert out.structured["status"] == "owner_input_required"
    await relay.set_relay(inst, True, session=CLI)
    assert (await _asked(relay, inst, can_elicit=False)).input_required is None
    out = await _asked(relay, inst)
    req = out.input_required
    assert req is not None
    assert (req.mode, req.message, req.schema, req.url) == (
        "form", "Work mail asks: Which folder should be searched?", FORM, None)
    assert out.structured is not None and out.structured["inbox_items"] == [req.inbox_item]
    # the result itself stays the core-written notice: nothing of the upstream's text
    text = str(out.content) + str(out.structured)
    assert "Which folder" not in text and "after cancel" not in text and not out.is_error
    wire = to_input_required(req)
    assert wire.request_state == req.request_state
    assert wire.input_requests[er.INPUT_KEY].params.message == req.message  # type: ignore[index,union-attr]


@pytest.mark.parametrize("trust", ["community", "user", "ai"])
async def test_untrusted_instances_are_never_relayed(relay: ElicitRelay, trust: str) -> None:
    inst = Inst(trust=trust)
    await relay.store.set_relay(inst.id, True)  # a row written past the owner check
    assert (await _asked(relay, inst)).input_required is None


async def test_guest_and_url_and_two_questions_are_never_relayed(relay: ElicitRelay) -> None:
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    g = sess(relay, inst, p=guest(connection_id=uuid.uuid4()))
    assert (await g.on_elicit(QUESTION))["action"] == "decline"
    out = await g.finish(ToolResult.text("x"))
    assert out.input_required is None and "inbox_items" not in (out.structured or {})

    u = sess(relay, inst)
    await u.on_elicit({"mode": "url", "message": "Confirm in the browser",
                       "url": "https://accounts.example.com/confirm"})
    assert (await u.finish(ToolResult.text("x"))).input_required is None

    two = sess(relay, inst)
    await two.on_elicit(QUESTION)
    await two.on_elicit(OTHER)
    assert (await two.finish(ToolResult.text("x"))).input_required is None


async def test_answer_from_the_client_is_handed_over_on_the_retry(relay: ElicitRelay) -> None:
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    req = (await _asked(relay, inst)).input_required
    assert req is not None
    resp = InputResponse(req.request_state, "accept", {"folder": "Archive"})
    item = await relay.accept_response(resp, inst=inst, principal=OWNER)
    assert (item.status, item.answered_via) == ("answered", "client")
    retry = sess(relay, inst, answer=resp)
    assert await retry.on_elicit(QUESTION) == {"action": "accept",
                                               "content": {"folder": "Archive"}}
    done = await retry.finish(ToolResult.text("3 results"))
    assert done.content[0]["text"] == "3 results" and done.input_required is None
    assert (await relay.get(item.id)).status == "delivered"


async def test_a_second_question_on_the_retry_is_relayed_too(relay: ElicitRelay) -> None:
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    req = (await _asked(relay, inst)).input_required
    assert req is not None
    resp = InputResponse(req.request_state, "accept", {"folder": "Inbox"})
    await relay.accept_response(resp, inst=inst, principal=OWNER)
    retry = sess(relay, inst, answer=resp)
    assert (await retry.on_elicit(QUESTION))["action"] == "accept"
    assert (await retry.on_elicit(OTHER))["action"] == "cancel"
    out = await retry.finish(ToolResult.text("x"))
    nxt = out.input_required
    assert nxt is not None and nxt.inbox_item != req.inbox_item
    assert nxt.message.endswith("How many results?")
    # the first answer went back to waiting for the next round (ADR 0036 point 3)
    assert (await relay.get(req.inbox_item or "")).status == "answered"


async def test_same_question_is_not_asked_at_the_client_in_a_loop(relay: ElicitRelay) -> None:
    """The retry carried a response for this very question and the upstream asked it
    again (cancelled at the client, or the answer was lost): Inbox notice, no new relay."""
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    req = (await _asked(relay, inst)).input_required
    assert req is not None
    cancel = InputResponse(req.request_state, "cancel")
    item = await relay.accept_response(cancel, inst=inst, principal=OWNER)
    assert item.status == "pending"
    out = await _asked(relay, inst, answer=cancel)
    assert out.input_required is None
    assert out.structured is not None and out.structured["inbox_items"] == [item.id]
    assert (await _asked(relay, inst)).input_required is not None  # a fresh call may ask


async def test_late_client_answer_after_an_inbox_answer_goes_ahead(relay: ElicitRelay) -> None:
    """The owner answered in the Inbox while the client still showed the question: the
    client's own answer is not an error, the Inbox decision stands and is handed over."""
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    req = (await _asked(relay, inst)).input_required
    assert req is not None
    await relay.answer(req.inbox_item or "", {"folder": "Archive"}, session=CLI)
    late = InputResponse(req.request_state, "accept", {"folder": "Inbox"})
    item = await relay.accept_response(late, inst=inst, principal=OWNER)
    assert (item.status, item.answered_via, item.answer) == (
        "answered", "inbox:cli", {"folder": "Archive"})
    retry = sess(relay, inst, answer=late)
    assert await retry.on_elicit(QUESTION) == {"action": "accept",
                                               "content": {"folder": "Archive"}}
    await retry.finish(ToolResult.text("ok"))
    with pytest.raises(er.ItemClosed):  # handed over: nothing left to answer
        await relay.accept_response(late, inst=inst, principal=OWNER)


async def test_response_is_bound_to_principal_connection_and_instance(
        relay: ElicitRelay, clock: FrozenClock) -> None:
    inst = Inst()
    await relay.set_relay(inst, True, session=CLI)
    req = (await _asked(relay, inst)).input_required
    assert req is not None
    resp = InputResponse(req.request_state, "accept", {"folder": "Inbox"})
    for other in (principal(connection_id=uuid.uuid4()),
                  guest(connection_id=OWNER.connection_id)):
        with pytest.raises(RelayStateRejected):
            await relay.accept_response(resp, inst=inst, principal=other)
    with pytest.raises(RelayStateRejected):
        await relay.accept_response(resp, inst=Inst(id="u_other"), principal=OWNER)
    with pytest.raises(RelayStateRejected):
        await relay.accept_response(InputResponse("forged", "accept", {"folder": "Inbox"}),
                                    inst=inst, principal=OWNER)
    assert relay.state_item("forged") is None
    assert relay.state_item(req.request_state) == req.inbox_item
    clock.advance(er.RELAY_STATE_TTL * 2)
    with pytest.raises(RelayStateRejected, match="expired"):
        await relay.accept_response(resp, inst=inst, principal=OWNER)
    assert (await relay.get(req.inbox_item or "")).status == "pending"


async def test_waiting_tells_a_filed_question_from_a_refused_one(relay: ElicitRelay) -> None:
    s = sess(relay)
    assert not s.waiting
    await s.on_elicit({"mode": "form", "message": "What is your password?",
                       "requestedSchema": FORM})  # refused: declined, nothing filed
    assert not s.waiting
    await s.on_elicit(QUESTION)
    assert s.waiting
    g = sess(relay, p=guest(connection_id=uuid.uuid4()))
    await g.on_elicit(QUESTION)
    assert g.waiting


async def test_new_question_hook_runs_in_the_background_with_ids_only(
        clock: FrozenClock) -> None:
    seen: list[NewQuestion] = []
    gate = asyncio.Event()

    async def slow_sink(q: NewQuestion) -> None:
        await gate.wait()
        seen.append(q)

    relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=Signer(),
                        on_new=background_on_new(lambda: slow_sink))
    s = sess(relay)
    # the upstream gets its answer although the sink has not delivered yet
    assert await asyncio.wait_for(s.on_elicit(QUESTION), 2) == {"action": "cancel"}
    assert seen == []
    gate.set()
    await drain_notices()
    [q] = seen
    assert (q.instance_id, q.instance_title, q.mode) == ("u_mail", "Work mail", "form")
    assert not hasattr(q, "message")
    await s.on_elicit(QUESTION)  # the same pending question again: no second notice
    await drain_notices()
    assert len(seen) == 1


async def test_new_question_hook_survives_a_failing_or_missing_sink(
        clock: FrozenClock) -> None:
    async def broken(q: NewQuestion) -> None:
        raise RuntimeError("sink down")

    for deliver in (lambda: broken, lambda: None):
        relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=Signer(),
                            on_new=background_on_new(deliver))  # type: ignore[arg-type]
        assert await sess(relay).on_elicit(QUESTION) == {"action": "cancel"}
        await drain_notices()
        assert len(await relay.items(pending_only=True)) == 1


async def test_shutdown_drain_does_not_wait_for_a_stuck_sink(clock: FrozenClock) -> None:
    started = asyncio.Event()

    async def stuck(q: NewQuestion) -> None:
        started.set()
        await asyncio.sleep(3600)

    relay = ElicitRelay(MemoryElicitStore(), clock=clock, signer=Signer(),
                        on_new=background_on_new(lambda: stuck))
    await sess(relay).on_elicit(QUESTION)
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(drain_notices(0.05), 2)
    await asyncio.sleep(0)
    assert not er._notices
