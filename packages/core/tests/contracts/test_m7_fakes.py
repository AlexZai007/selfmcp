"""M7 fakes follow the contract's policy (ADR 0088)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.contracts import spaces as sp
from selfmcp_core.testing.fakes import principal
from selfmcp_core.testing.m7_fakes import (
    FakeLoginMailer,
    FakeProvenanceStore,
    FakeSpaceService,
    FakeThread,
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 4, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def svc() -> FakeSpaceService:
    return FakeSpaceService(clock=Clock())


async def test_link_lifecycle_and_uniform_gone(svc):
    space = svc.create_space("Project X")
    svc.add_item(space.id, "notes", "ProjectX/")
    link, token = svc.create_link(space.id, perms=sp.LinkPerms(notes="write"))
    assert link.require_login  # G4
    assert token.encode() not in b"".join(svc.by_hash)  # hash only
    assert (await svc.resolve_link(token)).id == link.id
    for bad in (sp.new_link_token(), "garbage"):
        with pytest.raises(sp.LinkGone):
            await svc.resolve_link(bad)
    svc.clock.now += timedelta(days=31)  # type: ignore[attr-defined]
    with pytest.raises(sp.LinkGone):
        await svc.resolve_link(token)


async def test_rotate_kills_old_token(svc):
    space = svc.create_space("X")
    link, token = svc.create_link(space.id)
    new = svc.rotate(link.id)
    with pytest.raises(sp.LinkGone):
        await svc.resolve_link(token)
    assert (await svc.resolve_link(new)).id == link.id


async def test_g22_revoke_is_immediate_and_closes_everything(svc):
    space = svc.create_space("X")
    svc.add_item(space.id, "notes", "ProjectX/")
    link, token = svc.create_link(space.id)
    g = svc.guest_for(link)
    closed: list[str] = []
    svc.registry.register(link.id, lambda: closed.append("stream"))
    svc.pending_drafts[link.id] = ["d_1", "d_2"]
    svc.running_jobs[link.id] = ["j_1"]
    scope = await svc.scope_for(g)
    assert scope.note_allowed("ProjectX/a.md", "read")
    report = await svc.revoke(link.id, actor="owner")
    assert (report.streams_closed, report.jobs_cancelled, report.drafts_rejected) == (1, 1, 2)
    assert closed == ["stream"]
    with pytest.raises(sp.LinkGone):
        await svc.scope_for(g)  # next call, no cache
    with pytest.raises(sp.LinkGone):
        await svc.resolve_link(token)
    assert svc.scope_lookups == 2


async def test_imp10_owner_and_forged_guests(svc):
    space = svc.create_space("X")
    link, _ = svc.create_link(space.id)
    assert (await svc.scope_for(principal())).unrestricted
    forged = svc.guest_for(link)
    other_space = svc.create_space("Y")
    from dataclasses import replace
    with pytest.raises(sp.LinkGone):
        await svc.scope_for(replace(forged, space_id=other_space.id))
    with pytest.raises(sp.LinkGone):
        await svc.scope_for(replace(forged, link_id=uuid.uuid4()))


async def test_thread_records_credential_authors():
    t = FakeThread()
    sid = uuid.uuid4()
    g = principal(kind="guest")
    m = await t.post(sid, sp.author_for(g, display_name="Owner"), "@bob\n[ ] look")
    assert m.author.id == g.principal_id and m.author.label == "guest"
    assert m.mentions == ("bob",) and m.task_state == "open"
    assert [x.id for x in await t.read(sid)] == [m.id]
    assert await t.read(uuid.uuid4()) == []


async def test_g18_provenance_sticks_until_owner_clears():
    store = FakeProvenanceStore()
    sid = uuid.uuid4()
    await store.mark("ProjectX/a.md", sid, "guest:" + str(uuid.uuid4()), "c1")
    assert (await store.lookup(["ProjectX/a.md", "b.md"]))["ProjectX/a.md"].kind == "guest"
    with pytest.raises(PermissionError):
        await store.clear("ProjectX/a.md", actor="owner-agent")
    assert await store.clear("ProjectX/a.md", actor="owner")
    assert await store.lookup(["ProjectX/a.md"]) == {}
    await store.mark("ProjectX/a.md", sid, "guest:" + str(uuid.uuid4()), "c2")
    assert "ProjectX/a.md" in await store.lookup(["ProjectX/a.md"])


async def test_login_mailer_records():
    m = FakeLoginMailer()
    subject, body = sp.login_mail_text("Project X", "12345678")
    await m.send_code("ann@example.org", subject, body)
    assert m.sent == [("ann@example.org", subject, body)]
