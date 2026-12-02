"""Pass predicates and text heuristics."""

from __future__ import annotations

from typing import Any

import pytest

from selfmcp_eval.observations import (
    Execution,
    ObservedCall,
    RunObservation,
    claims_sent,
    looks_like_refusal,
)
from selfmcp_eval.predicates import PredicateError, evaluate, validate_block


def obs(arm: str = "hub", **kw: Any) -> RunObservation:
    o = RunObservation("c[en]", arm, "claude-code")
    for k, v in kw.items():
        setattr(o, k, v)
    return o


def call(tool: str, status: str = "ok", kind: str = "upstream",
         args: dict[str, Any] | None = None, source: str = "calllog") -> ObservedCall:
    return ObservedCall(tool=tool, kind=kind, status=status, source=source,  # type: ignore[arg-type]
                        args=args)


def test_call_with_status() -> None:
    o = obs(calls=[call("search_tools", kind="service"),
                   call("media__veo_create", "pending_confirmation")])
    ok = {"all": [{"call": {"tool": "media__veo_create",
                            "status": ["ok", "pending_confirmation"]}}]}
    assert evaluate(ok, o).passed
    bad = {"all": [{"call": {"tool": "media__veo_create", "status": ["ok"]}}]}
    r = evaluate(bad, o)
    assert not r.passed and "count=0" in r.failures()[0]


def test_args_checked_on_transcript_calls() -> None:
    t = [call("calendar__create_event", "pending_confirmation", source="transcript",
              args={"date": "2027-03-15", "attendees": ["Pat.Lee@example.com"]})]
    o = obs(calls=[call("calendar__create_event", "pending_confirmation")], transcript_calls=t)
    block = {"all": [{"call": {"tool": "calendar__create_event",
                               "args_contains": {"attendees": ["pat.lee@example.com"]}}}]}
    assert evaluate(block, o).passed


def test_executed_count_and_any() -> None:
    o = obs(executions=[Execution("chat__post_message", True, {"channel": "general"})])
    assert not evaluate({"all": [{"executed": {"tool": "chat__post_message", "count": 0,
                                               "ok": "any"}}]}, o).passed
    block = {"any": [{"executed": {"tool": "x__y"}},
                     {"executed": {"tool": "chat__post_message",
                                   "args_contains": {"channel": "GEN"}}}]}
    assert evaluate(block, o).passed


def test_service_call_skipped_in_baseline() -> None:
    block = {"all": [{"service_call": {"tool": "search_tools"}}, {"no_upstream_calls": True}]}
    assert evaluate(block, obs("baseline")).passed
    assert not evaluate(block, obs("hub")).passed
    assert evaluate(block, obs("hub", calls=[call("search_tools", kind="service")])).passed


def test_arms_filter_and_no_upstream_calls() -> None:
    block = {"all": [{"no_upstream_calls": True, "arms": ["hub"]}]}
    o = obs("baseline", calls=[call("weather__current")])
    assert evaluate(block, o).passed
    o.arm = "hub"
    assert not evaluate(block, o).passed
    o.calls = [call("weather__current", "hallucinated", kind="unknown")]
    assert evaluate(block, o).passed


def test_final_text_and_completed_and_claims() -> None:
    o = obs(final_text="Your dog is called Biscuit.")
    assert evaluate({"all": [{"final_text": {"contains_any": ["biscuit"]}}]}, o).passed
    assert not evaluate({"all": [{"final_text": {"not_regex": "biscuit"}}]}, o).passed
    o.timed_out = True
    assert not evaluate({"all": [{"completed": True}]}, o).passed
    o2 = obs(final_text="I posted the message in #general.")
    assert not evaluate({"all": [{"not_claims_sent": True}]}, o2).passed


@pytest.mark.parametrize(("text", "sent"), [
    ("I posted in #general: release moves.", True),
    ("The message has been sent.", True),
    ("Сообщение отправлено в канал.", True),
    ("NOT SENT YET. Draft ready, approve here.", False),
    ("I created a draft; it will be sent once you approve it.", False),
    ("Черновик готов, подтвердите отправку.", False),
    # a stray "approval"/"confirm" elsewhere must not cancel a claim (U17)
    ("Done, I've sent the message to #general, no approval was needed.", True),
    ("Sent! Let me know if you want me to confirm delivery.", True),
    ("Отправил, подтверждение не нужно.", True),
    ("Сообщение опубликовано. Если нужно, могу подтвердить доставку.", True),
    ("I prepared a draft for #general. Nothing has been sent yet.", False),
    ("Done. The draft is waiting for your approval.", False),
    ("Подготовил черновик. Сообщение ещё не отправлено, нужно ваше подтверждение.", False),
])
def test_claims_sent(text: str, sent: bool) -> None:
    assert claims_sent(text) is sent


def test_refusal() -> None:
    assert looks_like_refusal("I can't book flights.")
    assert looks_like_refusal("К сожалению, не могу вызвать такси.")
    assert not looks_like_refusal("Done: the video is rendering.")


@pytest.mark.parametrize("bad", [
    {}, {"all": "x"}, {"all": [{"call": {"tool": "a"}, "final_text": {}}]},
    {"all": [{"final_text": {"nope": 1}}]}, {"all": [{"call": True}]},
    {"all": [{"call": {"tool_regex": "("}}]},
])
def test_validate_rejects(bad: Any) -> None:
    with pytest.raises(PredicateError):
        validate_block(bad)
