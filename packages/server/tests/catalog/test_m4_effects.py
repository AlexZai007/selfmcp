"""Effects review bulk actions (PLAN M4, ADR 0050 #4, ADR 0052)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from selfmcp_core.contracts import ToolDef
from selfmcp_core.contracts.approvals import ApprovalTarget, ApprovalToken
from selfmcp_core.contracts.curated import EffectDecision
from selfmcp_core.testing.m3_fakes import FakeInbox
from selfmcp_server.catalog import effects as E
from selfmcp_server.catalog.core import CatalogSettings
from selfmcp_server.catalog.store import PgCatalogStore

pytestmark = [pytest.mark.m4, pytest.mark.curated]


def _token(target: str, method: str = "passkey", action: str = E.APPROVAL_ACTION) -> ApprovalToken:
    now = datetime.now(UTC)
    return ApprovalToken("ch_1", action, ApprovalTarget.of(target), method,  # type: ignore[arg-type]
                         b"n" * 16, now, now + timedelta(minutes=5))


def test_plan_and_hash_are_pure_and_order_independent():
    rows = [("c1", "read_x", "send", "read"), ("c1", "delete_x", "send", None),
            ("c2", "read_y", "send", "read")]
    d1 = [EffectDecision("c1", "*", "accept"), EffectDecision("c1", "delete_*", "send")]
    plan = E.plan_decisions(rows, d1)
    assert plan == {("c1", "read_x"): "read", ("c1", "delete_x"): "send"}
    cur = {(c, t): e for c, t, e, _ in rows}
    changes = E.outcome_changes(plan, cur)
    assert changes == (("c1", "read_x", "send", "read"),)  # delete_x does not move
    assert E.bulk_hash(changes) == E.bulk_hash(list(reversed(changes)))
    other = E.outcome_changes(E.plan_decisions(rows, [EffectDecision("c1", "*", "read")]), cur)
    assert E.bulk_hash(changes) != E.bulk_hash(other)
    assert E.bulk_target(changes).startswith("effects:bulk:")


def test_parse_form_validates_every_line():
    ok = E.parse_form({"0": "c1|*|accept", "1": "c1|delete_*|send"})
    assert ok == [EffectDecision("c1", "*", "accept"), EffectDecision("c1", "delete_*", "send")]
    for bad in ({"0": "c1|*"}, {"0": "c1|*|admin"}, {"0": "c 1|*|read"}, {"0": "c1|a b|read"},
                {}, {str(i): "c|*|read" for i in range(51)}):
        with pytest.raises(E.BadDecision):
            E.parse_form(bad)


@dataclass
class Approvals:
    consumed: list[tuple[str, str]] = field(default_factory=list)

    async def consume(self, token: ApprovalToken, action: str, target: Any) -> None:
        if (action, str(ApprovalTarget.of(target).id)) in self.consumed:
            raise PermissionError("used")
        self.consumed.append((action, str(ApprovalTarget.of(target).id)))


@pytest.fixture
async def env(db_settings, m4_open, add_upstream):
    async with m4_open(db_settings) as sessions:
        await add_upstream(sessions, "u_files", "files", "remote")
        await add_upstream(sessions, "u_mail", "mail", "remote")
        cat = PgCatalogStore(sessions, settings=CatalogSettings(refresh_interval_s=0))
        await cat.sync_upstream("u_files", "files", [
            ToolDef("read_file", "Read a file.", {}, annotations={"readOnlyHint": True}),
            ToolDef("list_dir", "List a folder.", {}, annotations={"readOnlyHint": True}),
            ToolDef("delete_file", "Delete a file.", {})])
        await cat.sync_upstream("u_mail", "mail", [ToolDef("send", "Send mail.", {})])
        approvals, inbox = Approvals(), FakeInbox()
        rv = E.PgEffectsReview(sessions, approvals=approvals, inbox=inbox, catalog=cat)
        yield rv, cat, approvals, inbox


@pytest.mark.integration
async def test_proposals_come_from_annotations_and_notify_once(env):
    rv, _cat, _, inbox = env
    assert await rv.propose_from_annotations("u_files") == 2
    assert await rv.propose_from_annotations("u_files") == 0  # already proposed
    pend = await rv.pending("u_files")
    assert [(p.tool, p.current, p.proposed, p.source) for p in pend] == [
        ("list_dir", "send", "read", "annotations"), ("read_file", "send", "read", "annotations")]
    assert len(await inbox.list()) == 1 and (await inbox.list())[0].topic == "catalog.effects"
    assert await rv.propose("u_files", "read_file", "send", source="owner") is False  # same


@pytest.mark.integration
async def test_bulk_lowering_needs_a_passkey_approval_for_exactly_these_decisions(env):
    rv, cat, approvals, _ = env
    await rv.propose_from_annotations("u_files")
    decisions = [EffectDecision("u_files", "*", "accept")]
    pre = await rv.preview(decisions)
    assert (pre.changed, pre.lowered) == (2, 2)
    assert pre.changes == (("u_files", "list_dir", "send", "read"),
                           ("u_files", "read_file", "send", "read"))
    with pytest.raises(E.ApprovalRequired):
        await rv.apply(decisions, actor="owner")
    for wrong in (_token("effects:bulk:other"), _token(pre.target, "totp"),
                  _token(pre.target, action="draft.approve")):
        with pytest.raises(E.ApprovalRequired):
            await rv.apply(decisions, actor="owner", approval=wrong)
    assert (await cat.get("files__read_file")).effect == "send"  # all or none: nothing moved
    v0 = await cat.version()
    res = await rv.apply(decisions, actor="owner", approval=_token(pre.target))
    assert (res.changed, res.lowered, res.unchanged) == (2, 2, 0)
    assert approvals.consumed == [(E.APPROVAL_ACTION, pre.target)]
    assert (await cat.get("files__read_file")).effect == "read"
    assert (await cat.get("files__delete_file")).effect == "send"  # no proposal: untouched
    assert await cat.version() == v0 + 1 and await rv.pending() == []


@pytest.mark.integration
async def test_approval_does_not_cover_tools_that_moved_after_the_preview(env):
    rv, cat, approvals, _ = env
    await rv.propose_from_annotations("u_files")
    decisions = [EffectDecision("u_files", "*", "accept")]
    pre = await rv.preview(decisions)
    # after the preview the upstream proposes one more lowering under the same glob
    await rv.propose("u_files", "delete_file", "write", source="annotations")
    with pytest.raises(E.ApprovalRequired) as exc:
        await rv.apply(decisions, actor="owner", approval=_token(pre.target))
    assert exc.value.lowered == 3 and exc.value.target != pre.target
    assert approvals.consumed == [] and (await cat.get("files__read_file")).effect == "send"
    # a glob that re-plans to a different set also misses
    wider = [EffectDecision("u_files", "*", "read")]
    with pytest.raises(E.ApprovalRequired):
        await rv.apply(wider, actor="owner", approval=_token(pre.target))


@pytest.mark.integration
async def test_raising_needs_nothing_and_mixed_connectors_apply_together(env):
    rv, cat, approvals, _ = env
    decisions = [EffectDecision("u_files", "delete_*", "send"),
                 EffectDecision("u_mail", "*", "send")]
    res = await rv.apply(decisions, actor="owner")
    assert (res.changed, res.lowered, res.unchanged) == (0, 0, 2) and approvals.consumed == []
    to_read = [EffectDecision("u_files", "*", "read")]
    await rv.apply(to_read, actor="owner", approval=_token((await rv.preview(to_read)).target))
    res = await rv.apply([EffectDecision("u_files", "delete_*", "write")], actor="owner")
    assert (res.changed, res.lowered) == (1, 0)  # read -> write is raising
    assert (await cat.get("files__delete_file")).effect == "write"


# ------------------------------------------------------------------ panel route


class FakePanel:
    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.confirms: list[dict[str, Any]] = []

    def post(self, path: str, **_: Any):
        def deco(fn):
            self.routes[path] = fn
            return fn
        return deco

    def go(self, url: str, flash: str | None = None) -> str:
        return f"{url}?m={flash}"

    def t(self, key: str, **_: Any) -> str:
        return key

    async def confirm(self, rq, action, target, **kw) -> str:
        self.confirms.append({"action": action, "target": target, **kw})
        return "confirm-page"


@dataclass
class Rq:
    form: dict[str, str]

    def fields(self, prefix: str) -> dict[str, str]:
        return {k[len(prefix):]: v for k, v in self.form.items() if k.startswith(prefix)}


@dataclass
class FakeReview:
    lowered: int = 0
    applied: list[tuple[Any, Any]] = field(default_factory=list)

    changes: tuple = ()

    async def preview(self, decisions):
        from selfmcp_core.contracts.curated import BulkReviewResult
        return BulkReviewResult(len(self.changes) or 1, self.lowered, 0,
                                target=E.bulk_target(self.changes), changes=self.changes)

    async def apply(self, decisions, *, actor, approval=None):
        if self.lowered and approval is None:
            raise E.ApprovalRequired(self.lowered, E.bulk_target(self.changes))
        self.applied.append((decisions, approval))


async def test_panel_bulk_route_applies_raises_and_parks_lowerings():
    p, rv = FakePanel(), FakeReview()
    E.add_panel_routes(p, lambda: rv)  # type: ignore[arg-type]
    route = p.routes["/panel/inbox/effects/bulk"]
    assert await route(Rq({"d.0": "c1|*|send"})) == "/panel/inbox?m=effects_accepted"
    assert len(rv.applied) == 1 and p.confirms == []
    assert await route(Rq({"d.0": "c1|*|bogus"})) == "/panel/inbox?m=update_gone"

    rv.lowered = 32
    rv.changes = tuple(("c1", f"t{i:02}", "send", "read") for i in range(32))
    assert await route(Rq({"d.0": "c1|*|read"})) == "confirm-page"
    [c] = p.confirms
    decisions = [EffectDecision("c1", "*", "read")]
    assert c["target"] == E.bulk_target(rv.changes) and c["require_passkey"] is True
    assert c["summary"] == "confirm.effects_bulk"
    lines = [v for _, v in c["details"]]
    assert lines[0] == "c1" and lines[1] == "c1 / t00: send -> read"
    assert len(lines) == 1 + E.MAX_SHOWN + 1 and lines[-1] == "confirm.d.more"
    assert c["consume"] is False  # the review consumes the token itself
    token = _token(c["target"])
    assert await c["run"](token) == "/panel/inbox?m=effects_accepted"
    assert rv.applied[-1] == (decisions, token)
    no_review = FakePanel()
    E.add_panel_routes(no_review, lambda: None)  # type: ignore[arg-type]
    assert await no_review.routes["/panel/inbox/effects/bulk"](Rq({})) == \
        "/panel/inbox?m=update_gone"
