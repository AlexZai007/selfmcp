"""Effects review with bulk actions (PLAN M4; ARCH §4.10; ADR 0050 #4, ADR 0052).

Proposals live on ``tool_catalog.effect_proposed(_source)``: written by ``propose`` (manifest
of a non-curated connector, MCP annotations, registry ``_meta``) and decided in bulk from
the panel Inbox: "every tool of this connector -> read", "accept all proposals of X",
"``delete_*`` -> send". One bulk action is all or none. Raising an effect needs nothing;
any lowering (send -> write -> read) needs a passkey approval for ``connector.update`` on
``effects:bulk:<hash>``, the hash being over the planned outcome (sorted (connector, tool,
current, new) changes): a tool a re-list adds under the same glob, or a proposal that
changed after the preview, gives another hash, so the approval never covers it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalService, ApprovalToken
from selfmcp_core.contracts.curated import (
    BulkReviewResult,
    EffectDecision,
    EffectProposal,
    EffectProposalSource,
    is_lowering,
)
from selfmcp_core.contracts.inbox import Inbox, InboxItem
from selfmcp_core.contracts.types import Effect

if TYPE_CHECKING:
    from selfmcp_server.panel.core import Panel

APPROVAL_ACTION: Final = "connector.update"
MAX_DECISIONS = 50
_CID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_GLOB = re.compile(r"^[A-Za-z0-9_*?.\-]{1,100}$")
_EFFECTS = ("read", "write", "send", "accept")


class ApprovalRequired(PermissionError):
    """A lowering without a valid approval for exactly these decisions: nothing changed."""

    def __init__(self, lowered: int, target: str) -> None:
        super().__init__(f"{lowered} effects would be lowered")
        self.lowered = lowered
        self.target = target


class BadDecision(ValueError):
    pass


Change = tuple[str, str, str, str]  # (connector, tool, current, new)


def outcome_changes(plan: Mapping[tuple[str, str], Effect],
                    current: Mapping[tuple[str, str], str]) -> tuple[Change, ...]:
    """The tools a plan actually moves, sorted: what the owner approves."""
    return tuple(sorted((cid, tool, current[(cid, tool)], new)
                        for (cid, tool), new in plan.items() if current[(cid, tool)] != new))


def bulk_hash(changes: Sequence[Change]) -> str:
    lines = sorted("\0".join(c) for c in changes)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:32]


def bulk_target(changes: Sequence[Change]) -> str:
    return f"effects:bulk:{bulk_hash(changes)}"


def check_decisions(decisions: Sequence[EffectDecision]) -> list[EffectDecision]:
    if not 1 <= len(decisions) <= MAX_DECISIONS:
        raise BadDecision(f"1-{MAX_DECISIONS} decisions per bulk action")
    out: list[EffectDecision] = []
    for d in decisions:
        if not _CID.fullmatch(d.connector_id) or not _GLOB.fullmatch(d.tools) \
                or d.effect not in _EFFECTS:
            raise BadDecision("bad decision")
        if d not in out:
            out.append(d)
    return out


def parse_form(fields: Mapping[str, str]) -> list[EffectDecision]:
    """Panel form ``d.<n> = "<connector>|<glob>|<effect>"`` -> decisions."""
    out: list[EffectDecision] = []
    for _, raw in sorted(fields.items()):
        parts = raw.split("|")
        if len(parts) != 3:
            raise BadDecision("bad decision")
        out.append(EffectDecision(parts[0].strip(), parts[1].strip() or "*",
                                  parts[2].strip()))  # type: ignore[arg-type]
    return check_decisions(out)


def plan_decisions(rows: Sequence[tuple[str, str, Effect, Effect | None]],
                   decisions: Sequence[EffectDecision]) -> dict[tuple[str, str], Effect]:
    """rows = (connector, tool, current effect, proposed or None) -> new effect per tool.
    Later decisions win over earlier ones for the same tool."""
    plan: dict[tuple[str, str], Effect] = {}
    for d in decisions:
        for cid, tool, _cur, proposed in rows:
            if cid != d.connector_id or not d.matches(tool):
                continue
            if d.effect == "accept":
                if proposed is not None:
                    plan[(cid, tool)] = proposed
            else:
                plan[(cid, tool)] = d.effect
    return plan


_ROWS = (
    "SELECT t.id, COALESCE(u.connector_id, u.id) AS cid, t.name, t.effect, t.effect_proposed, "
    "t.effect_proposed_source, t.upstream_id FROM tool_catalog t "
    "JOIN upstream u ON u.id = t.upstream_id WHERE t.status <> 'gone'")


class PgEffectsReview:
    """``contracts.curated.EffectsReview`` over ``tool_catalog``. ``catalog`` (the catalog
    store) is told to refresh after a change so calls see the new effect at once."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession] | Any, *,
                 approvals: ApprovalService | None = None, inbox: Inbox | None = None,
                 catalog: Any | None = None, clock: Clock = system_clock) -> None:
        self._src = sessions
        self.approvals = approvals
        self.inbox = inbox
        self.catalog = catalog
        self.clock = clock

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        src = self._src
        return src if isinstance(src, async_sessionmaker) else src()  # type: ignore[no-any-return]

    async def propose(self, upstream_id: str, tool: str, proposed: Effect, *,
                      source: EffectProposalSource) -> bool:
        """File a proposal (no-op when it equals the current effect). Notifies the Inbox
        once per connector while a notice is pending."""
        async with self.sessions() as s, s.begin():
            n = (await s.execute(text(
                "UPDATE tool_catalog SET effect_proposed = :p, effect_proposed_source = :src, "
                "updated_at = now() WHERE upstream_id = :u AND name = :n AND effect <> :p "
                "AND status <> 'gone'"),
                {"p": proposed, "src": source, "u": upstream_id, "n": tool})).rowcount  # type: ignore[attr-defined]
            cid = (await s.execute(text(
                "SELECT COALESCE(connector_id, id) FROM upstream WHERE id = :u"),
                {"u": upstream_id})).scalar()
        if n and self.inbox is not None:
            now = self.clock.now()
            await self.inbox.add(InboxItem(
                id=ids.inbox_notice_id(), kind="notice", topic="catalog.effects",
                status="pending", created_at=now, expires_at=now + timedelta(days=30),
                upstream_id=upstream_id, body={"connector": cid},
                dedupe_key=f"catalog.effects:{cid}"))
        return bool(n)

    async def propose_from_annotations(self, upstream_id: str) -> int:
        """MCP ``readOnlyHint: true`` on a tool still classified ``send`` -> propose
        ``read`` (source ``annotations``); upstream hints never apply on their own."""
        async with self.sessions() as s:
            rows = (await s.execute(text(
                "SELECT name FROM tool_catalog WHERE upstream_id = :u AND effect = 'send' "
                "AND status = 'active' AND (annotations ->> 'readOnlyHint') = 'true' "
                "AND effect_proposed IS NULL"), {"u": upstream_id})).scalars().all()
        n = 0
        for name in rows:
            n += await self.propose(upstream_id, name, "read", source="annotations")
        return n

    async def pending(self, connector_id: str | None = None) -> Sequence[EffectProposal]:
        async with self.sessions() as s:
            rows = (await s.execute(text(
                _ROWS + " AND t.effect_proposed IS NOT NULL "
                "AND (CAST(:c AS text) IS NULL OR COALESCE(u.connector_id, u.id) = :c) "
                "ORDER BY cid, t.name"), {"c": connector_id})).all()
        return [EffectProposal(r.cid, r.name, r.effect, r.effect_proposed,
                               r.effect_proposed_source or "manifest",
                               _reason(r.effect, r.effect_proposed)) for r in rows]

    async def preview(self, decisions: Sequence[EffectDecision]) -> BulkReviewResult:
        """What ``apply`` would do, without doing it (the panel asks for a passkey only
        when ``lowered`` > 0)."""
        decisions = check_decisions(decisions)
        async with self.sessions() as s:
            plan, rows = await self._plan(s, decisions)
        return _result(plan, {(r.cid, r.name): r.effect for r in rows})

    async def _plan(self, s: AsyncSession, decisions: Sequence[EffectDecision]
                    ) -> tuple[dict[tuple[str, str], Effect], list[Any]]:
        cids = sorted({d.connector_id for d in decisions})
        rows = (await s.execute(text(
            _ROWS + " AND COALESCE(u.connector_id, u.id) = ANY(:c) ORDER BY t.id FOR UPDATE OF t"),
            {"c": cids})).all()
        plan = plan_decisions([(r.cid, r.name, r.effect, r.effect_proposed) for r in rows],
                              decisions)
        return plan, list(rows)

    async def apply(self, decisions: Sequence[EffectDecision], *, actor: str,
                    approval: Any | None = None) -> BulkReviewResult:
        decisions = check_decisions(decisions)
        version: int | None = None
        async with self.sessions() as s, s.begin():
            plan, rows = await self._plan(s, decisions)
            by_key = {(r.cid, r.name): r for r in rows}
            # re-planned under the row locks: the approval must name exactly this outcome
            result = _result(plan, {k: r.effect for k, r in by_key.items()})
            lowered, target = result.lowered, result.target
            if lowered:
                if not isinstance(approval, ApprovalToken) or not approval.covers(
                        APPROVAL_ACTION, target) or approval.method != "passkey":
                    raise ApprovalRequired(lowered, target)
                if self.approvals is not None:  # single use (ADR 0040 #1)
                    await self.approvals.consume(approval, APPROVAL_ACTION, target)  # type: ignore[arg-type]
            now = self.clock.now()
            changed = 0
            for k, eff in plan.items():
                r = by_key[k]
                if r.effect != eff:
                    changed += 1
                await s.execute(text(
                    "UPDATE tool_catalog SET effect = :e, effect_source = 'owner', "
                    "effect_proposed = NULL, effect_proposed_source = NULL, "
                    "effect_reviewed_at = :at, effect_reviewed_by = :by, updated_at = now() "
                    "WHERE id = :id"), {"e": eff, "at": now, "by": actor[:80], "id": r.id})
            if changed:
                version = int((await s.execute(text(
                    "UPDATE catalog_state SET version = version + 1, "
                    "changed_at = clock_timestamp() WHERE id = 1 RETURNING version"))
                ).scalar_one())
        if version is not None and self.catalog is not None:
            invalidate = getattr(self.catalog, "invalidate", None)
            if invalidate is not None:
                invalidate()
            publish = getattr(self.catalog, "_publish", None)
            if publish is not None:
                await publish(version)
        return result


def _result(plan: Mapping[tuple[str, str], Effect],
            current: Mapping[tuple[str, str], str]) -> BulkReviewResult:
    changes = outcome_changes(plan, current)
    lowered = sum(1 for c in changes if is_lowering(cast(Effect, c[2]), cast(Effect, c[3])))
    return BulkReviewResult(len(changes), lowered, len(plan) - len(changes),
                            target=bulk_target(changes), changes=changes)


def _reason(cur: str, proposed: str) -> str:
    return f"{cur} -> {proposed}"


# ------------------------------------------------------------------ panel bulk actions

ReviewGetter = Callable[[], Any]
BACK = "/panel/inbox"
MAX_SHOWN = 30  # per-tool lines on the confirm page; the rest is counted


def add_panel_routes(p: Panel, review: ReviewGetter) -> None:
    """``POST /panel/inbox/effects/bulk`` with ``d.<n> = connector|glob|effect``. Raising
    or unchanged effects apply at once; a lowering goes through the passkey confirm page
    for exactly this set of decisions (``require_passkey``)."""
    from selfmcp_server.panel.core import Rq

    @p.post("/panel/inbox/effects/bulk")
    async def effects_bulk(rq: Rq) -> Any:
        rv = review()
        if rv is None:
            return p.go(BACK, "update_gone")
        try:
            decisions = parse_form(rq.fields("d."))
            pre = await rv.preview(decisions)
        except BadDecision:
            return p.go(BACK, "update_gone")
        if not pre.lowered:
            await rv.apply(decisions, actor="owner")
            return p.go(BACK, "effects_accepted")

        async def run(token: ApprovalToken) -> str:
            try:
                await rv.apply(decisions, actor="owner", approval=token)
            except ApprovalRequired:  # the outcome moved since the preview: start again
                return BACK + "?m=update_gone"
            return BACK + "?m=effects_accepted"

        cids = ", ".join(sorted({d.connector_id for d in decisions}))
        details = [(p.t("confirm.d.connector"), cids)]
        for cid, tool, cur, new in pre.changes[:MAX_SHOWN]:
            details.append((p.t("confirm.d.tool"), f"{cid} / {tool}: {cur} -> {new}"))
        if len(pre.changes) > MAX_SHOWN:
            details.append((p.t("confirm.d.tool"),
                            p.t("confirm.d.more", n=len(pre.changes) - MAX_SHOWN)))
        return await p.confirm(rq, APPROVAL_ACTION, pre.target, back=BACK, run=run,
                               consume=False, require_passkey=True,
                               summary=p.t("confirm.effects_bulk", lowered=pre.lowered,
                                           changed=pre.changed),
                               details=details)


__all__ = ["APPROVAL_ACTION", "ApprovalRequired", "BadDecision", "PgEffectsReview",
           "add_panel_routes", "bulk_hash", "bulk_target", "check_decisions", "outcome_changes",
           "parse_form", "plan_decisions"]
