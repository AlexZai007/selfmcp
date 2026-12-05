"""WS-Spaces end to end on Postgres (G16, G22; ADR 0091): real guest calls through the
gateway dispatcher, the real outbox and the real job store. No row is seeded by hand.

- a guest draft carries its link (``outbox.link_id``): the budget counts it, revoke rejects
  it, and approve refuses a guest draft whose link is gone even if revoke missed it;
- a guest call that went to the background is persisted with its principal, cancelled on
  revoke (its side effect never happens) and stays ``interrupted``.

Run: SELFMCP_TEST_DATABASE_URL=... uv run pytest tests/integration/spaces -m m7 -q
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import text

from selfmcp_core.contracts import Approval, ToolResult
from selfmcp_core.contracts.spaces import GuestDenied, LinkPerms, ToolGrant
from selfmcp_core.testing.fakes import StaticToolProvider, call_context, tool_def
from selfmcp_core.testing.fakes import guest as guest_principal
from selfmcp_server.modules.outbox.service import ConnectionRevoked, DraftNotPending

pytestmark = [pytest.mark.integration, pytest.mark.m7]


class Upstream:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def send(self, args: dict[str, Any], ctx: Any) -> ToolResult:
        self.sent.append(args)
        return ToolResult.text("sent")

    async def slow(self, args: dict[str, Any], ctx: Any) -> ToolResult:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.sent.append({"slow": args})  # the side effect a revoke must prevent
        return ToolResult.text("done")


@pytest.fixture
def harness(db_settings, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG", "SPACES"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    monkeypatch.setenv("SELFMCP_GATEWAY_SOFT_DEADLINE_S", "0.2")
    support.write_dev_env(db_settings.data_dir, {})
    up = Upstream()
    prov = StaticToolProvider("tb", [
        tool_def("send_message", "Send a message.", effect="send",
                 schema={"type": "object", "properties": {"text": {"type": "string"}},
                         "required": ["text"]}),
        tool_def("slow_lookup", "A slow read.", effect="read",
                 schema={"type": "object", "properties": {"q": {"type": "string"}}}),
    ], handlers={"send_message": up.send, "slow_lookup": up.slow}, kind="remote")
    prov.trust = "first_party"  # type: ignore[attr-defined]
    prov.egress = "none"  # type: ignore[attr-defined]

    def catalog(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))

    def upstream(ctx):
        ctx.add_builtin_provider(prov)

    def make():
        return support.Harness(db_settings, extra=[catalog, upstream,
                                                   "selfmcp_server.modules.spaces"])

    return make, up, prov


async def _setup(h, prov) -> tuple[Any, Any, Any]:
    # The FK row for the in-process test upstream. Not kind 'remote': the registry would
    # build a network client for it and shadow the in-process provider.
    async with h.ctx.engine.begin() as c:
        await c.execute(text("INSERT INTO upstream (id, ns, kind) VALUES (:u, 'tb', 'builtin') "
                             "ON CONFLICT DO NOTHING"), {"u": prov.id})
    await h.services.catalog.sync_upstream(prov.id, "tb", await prov.list_tools())
    spaces = h.services.spaces.service
    space = await spaces.create_space("E2E")
    await spaces.add_item(space.id, "notes", "E2E/")
    grants = []
    for name in ("tb__send_message", "tb__slow_lookup"):
        await spaces.add_item(space.id, "tool", name)
        grants.append(ToolGrant(name, (await h.services.catalog.get(name)).def_hash))
    link, _token = await spaces.create_link(space.id, label="partner", perms=LinkPerms(
        notes="read", tools=tuple(grants)))
    gid = await spaces.anonymous_guest_id(link.id)
    g = guest_principal(space_id=space.id, link_id=link.id, guest_id=gid)
    return spaces, link, g


async def _guest_call(h, spaces, g, name: str, args: dict[str, Any]) -> Any:
    """What guest_front does for a call that needs the owner: budget, then dispatch, as
    one step per link."""
    scope = await spaces.scope_for(g)
    async with spaces.draft_slot(scope):
        await spaces.check_draft_budget(scope)
        return await h.dispatcher.dispatch(name, args, call_context(g))


async def test_guest_drafts_carry_the_link_budget_and_revoke(harness):
    make, up, prov = harness
    async with make() as h:
        spaces, link, g = await _setup(h, prov)
        ids = []
        for i in range(5):
            out = await _guest_call(h, spaces, g, "tb__send_message", {"text": f"m{i}"})
            assert out.status == "pending_confirmation", out.result
            ids.append(out.draft_id)
        async with h.ctx.engine.connect() as c:
            rows = (await c.execute(text(
                "SELECT link_id, principal_id FROM outbox WHERE id = ANY(:i)"),
                {"i": ids})).all()
        assert {r[0] for r in rows} == {link.id}
        assert {r[1] for r in rows} == {g.principal_id}
        with pytest.raises(GuestDenied) as exc:  # the 6th pending draft
            await _guest_call(h, spaces, g, "tb__send_message", {"text": "m5"})
        assert exc.value.code == "quota_exceeded"

        flush = getattr(h.services.calllog, "flush", None)
        if flush is not None:
            await flush()
        seen = await spaces.activity(link.space_id)  # the Share screen's guest activity
        assert seen and {a.principal_id for a in seen} == {g.principal_id}
        assert {a.link_id for a in seen} == {link.id} and seen[0].tool == "tb__send_message"

        report = await spaces.revoke(link.id, actor="owner")
        assert report.drafts_rejected == 5
        ob = h.services.outbox
        with pytest.raises(DraftNotPending):
            await ob.approve(ids[0], Approval("cli", "owner-cli", ob.clock.now()))
        assert up.sent == []


async def test_approve_refuses_a_guest_draft_whose_link_is_gone(harness):
    make, up, prov = harness
    async with make() as h:
        spaces, link, g = await _setup(h, prov)
        out = await _guest_call(h, spaces, g, "tb__send_message", {"text": "x"})
        # the link dies without the revoke transaction (expiry, or a revoke that missed it)
        async with h.ctx.engine.begin() as c:
            await c.execute(text("UPDATE share_link SET expires_at = now() - interval '1 s' "
                                 "WHERE id = :l"), {"l": link.id})
        ob = h.services.outbox
        with pytest.raises(ConnectionRevoked):
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        assert (await ob.get(out.draft_id)).status == "rejected"
        assert up.sent == []


async def test_revoke_cancels_a_running_guest_job(harness):
    make, up, prov = harness
    async with make() as h:
        spaces, link, g = await _setup(h, prov)
        out = await h.dispatcher.dispatch("tb__slow_lookup", {"q": "x"}, call_context(g))
        assert out.status == "running" and out.job_id
        await asyncio.wait_for(up.started.wait(), 5)
        async with h.ctx.engine.connect() as c:
            pid = (await c.execute(text("SELECT principal_id FROM job WHERE id = :i"),
                                   {"i": out.job_id})).scalar_one()
        assert pid == g.principal_id
        report = await spaces.revoke(link.id, actor="owner")
        assert report.jobs_cancelled == 1 and report.streams_closed >= 1
        up.release.set()
        await h.dispatcher.jobs.wait_all()
        assert up.cancelled and up.sent == []
        async with h.ctx.engine.connect() as c:
            status, err = (await c.execute(text(
                "SELECT status, error_scrubbed FROM job WHERE id = :i"),
                {"i": out.job_id})).one()
        assert status == "interrupted" and "revoked" in err
