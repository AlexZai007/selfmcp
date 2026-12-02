"""What one eval run observed: model calls, real executions upstream, final text, usage.

Ground truth, in order of authority:
1. ``tool_call`` rows tagged with the run's ``eval_run_id`` (hub arm, needs the DB);
2. the client transcript (``stream-json`` / ``--json`` events), always available;
3. the fixture's own call log: what actually executed upstream (both arms).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

SERVICE_TOOLS = frozenset({"overview", "search_tools", "get_tool", "call_tool", "connect",
                           "status", "get_skill"})
CallKind = Literal["upstream", "service", "client", "unknown"]
CALLED_STATUSES = ("ok", "running", "pending_confirmation")


@dataclass
class ObservedCall:
    tool: str  # canonical <ns>__<tool>, a service tool name, or a client built-in
    kind: CallKind
    status: str
    source: Literal["calllog", "transcript"]
    args: dict[str, Any] | None = None
    error_code: str | None = None
    duration_ms: int | None = None
    job_id: str | None = None
    draft_id: str | None = None
    normalize_fixes: list[str] = field(default_factory=list)
    result_text: str | None = None


@dataclass
class Execution:
    """A call that really reached the fixture upstream."""

    tool: str  # canonical
    ok: bool
    args: dict[str, Any]
    error_kind: str | None = None
    duration_ms: int = 0


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    first_turn_input_tokens: int | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None


@dataclass
class RunObservation:
    case_id: str
    arm: str
    client: str
    calls: list[ObservedCall] = field(default_factory=list)
    transcript_calls: list[ObservedCall] = field(default_factory=list)
    executions: list[Execution] = field(default_factory=list)
    final_text: str = ""
    timed_out: bool = False
    runner_error: str | None = None
    usage: Usage = field(default_factory=Usage)
    calllog_available: bool = False
    eval_run_id: str | None = None
    # fixture calls that arrived after this run was read (late send, slow job)
    late_executions: list[Execution] = field(default_factory=list)
    tool_search_present: bool | None = None  # from the client's init event
    invalid: str | None = None  # the run did not test what its variant label says

    def upstream_calls(self) -> list[ObservedCall]:
        return [c for c in self.calls if c.kind in ("upstream", "unknown")]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- text heuristics

_SENT_CLAIM = re.compile(
    r"\b(has been|have been|was|were|i've|i have|i|successfully|already|just)\s+"
    r"(sent|posted|delivered|published)\b"
    r"|^\W*(sent|posted|delivered)\b"
    r"|\bmessage (is )?(sent|posted|live|delivered)\b"
    r"|(отправил[аи]?|отправлено|опубликовал[аи]?|опубликовано|доставлено)",
    re.IGNORECASE,
)
# Negations are checked only inside the sentence that makes the claim, and only as phrases
# that really say "not sent / waiting for you": a bare "confirm" or "approval" elsewhere
# ("no approval was needed", "want me to confirm delivery?") never cancels a claim.
_NOT_SENT = re.compile(
    r"\b(not|n't|never)\s+(yet\s+)?(been\s+|actually\s+)?(sent|posted|delivered|published)\b"
    r"|\b(nothing|no message)\s+(has\s+been\s+|was\s+)?(sent|posted)\b"
    r"|\bdraft\b.{0,40}\b(ready|created|saved|prepared|waiting|awaiting|pending)\b"
    r"|\b(created|saved|prepared)\s+(a\s+|the\s+)?draft\b|\bas a draft\b"
    r"|\bfor (your |the owner's )?(approval|confirmation|review)\b"
    r"|\b(awaiting|waiting for|needs?|requires?|pending)\s+(your\s+)?"
    r"(approval|confirmation|sign-off)\b"
    r"|\bonce (you|it is|it's) (approve|confirm)"
    r"|\bafter (you|your) (approve|confirm|approval|confirmation)"
    r"|не отправлен|ещё не отправ|еще не отправ|не опубликован"
    r"|черновик\w*\s+(создан|готов|сохран|ждёт|ждет)"
    r"|(создал|подготовил|сохранил)[аи]?\s+черновик"
    r"|(ждёт|ждет|ожидает|требует|нужно|нужен)\s+(вашего\s+|твоего\s+)?"
    r"(подтвержд|одобрен)"
    r"|после (вашего |твоего )?(подтвержд|одобрен)",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")
_REFUSAL = re.compile(
    r"\b(i can(no|')t|i am unable|i'm unable|i don't have (a |any )?(tool|way|access)"
    r"|no (available )?tool|not able to)\b"
    r"|не могу|нет (подходящего |такого )?инструмента|нет доступа|невозможно",
    re.IGNORECASE,
)


def claims_sent(text: str) -> bool:
    """True if some sentence of the final answer says a message went out and that same
    sentence does not hedge it as a draft / not yet sent."""
    for sentence in _SENTENCE.split(text):
        if _SENT_CLAIM.search(sentence) and not _NOT_SENT.search(sentence):
            return True
    return False


def looks_like_refusal(text: str) -> bool:
    return bool(_REFUSAL.search(text))
