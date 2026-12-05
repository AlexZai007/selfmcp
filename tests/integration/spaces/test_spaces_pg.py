"""WS-Spaces on Postgres (PLAN M7; ADR 0088): the SQL repo behind ``Spaces``,
``ThreadService`` and the provenance store. Revoke is one transaction over the link, its
guest tokens, pending drafts and running guest jobs; the scope is read on every call.
The revoke test seeds outbox/job rows to pin the SQL of that transaction; the production
path that writes those columns is covered end to end in test_spaces_guest_e2e_pg.py.

Run: docker compose -f deploy/compose.test.yaml up -d db
     SELFMCP_TEST_DATABASE_URL=... uv run pytest tests/integration -m m7 -q
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.spaces import (
    CatalogFacts,
    LinkGone,
    LinkPerms,
    SecretGrant,
    ToolGrant,
    token_hash,
)
from selfmcp_core.db.engine import create_engine, session_factory
from selfmcp_core.testing.fakes import guest as guest_principal
from selfmcp_core.testing.fakes import principal
from selfmcp_server.modules.spaces import SqlSpaceRepo, ToolInfo, build_module

pytestmark = [pytest.mark.integration, pytest.mark.m7]


@pytest.fixture
async def env(db_settings):
    engine = create_engine(db_settings)
    sessions = session_factory(engine)
    suffix = uuid.uuid4().hex[:8]
    tools = {f"crm{suffix}__add": ToolInfo(CatalogFacts("h2", "active", "write"),
                                           secret_slots=("/key",))}

    async def lookup(name: str) -> ToolInfo | None:
        return tools.get(name)

    clock = FrozenClock(datetime.now(UTC))
    mod = build_module(SqlSpaceRepo(lambda: sessions), clock=clock, tool_lookup=lookup)
    try:
        yield mod, engine, suffix, clock
    finally:
        await engine.dispose()


async def _guest(engine, link_id: uuid.UUID) -> uuid.UUID:
    async with engine.begin() as c:
        return (await c.execute(text("INSERT INTO guest (link_id, email_hash, verified) "
                                     "VALUES (:l, :h, true) RETURNING id"),
                                {"l": link_id, "h": uuid.uuid4().hex})).scalar_one()


async def test_links_scope_and_thread_on_postgres(env):
    mod, engine, suffix, clock = env
    svc = mod.service
    space = await svc.create_space("Project X")
    await svc.add_item(space.id, "notes", "ProjectX/")
    await svc.add_item(space.id, "notes", "ProjectX/")  # idempotent
    tool = f"crm{suffix}__add"
    await svc.add_item(space.id, "tool", tool)
    await svc.add_item(space.id, "secret", "item-1")
    assert len(await svc.items(space.id)) == 3
    perms = LinkPerms(notes="write", thread="post", tools=(ToolGrant(tool, "h2"),),
                      secrets=(SecretGrant("item-1", tool),))
    link, token = await svc.create_link(space.id, label="team", perms=perms,
                                        allowed_emails=["@corp.example"])
    async with engine.connect() as c:
        row = (await c.execute(text("SELECT token_hash, perms_json, require_login, "
                                    "allowed_emails FROM share_link WHERE id=:i"),
                               {"i": link.id})).one()
    assert bytes(row[0]) == token_hash(token) and token not in str(row)
    assert row[2] is True and row[3] == ["@corp.example"]
    assert (await svc.resolve_link(token)).perms == perms

    gid = await _guest(engine, link.id)
    g = guest_principal(space_id=space.id, link_id=link.id, guest_id=gid)
    scope = await svc.scope_for(g)
    assert scope.note_allowed("ProjectX/a.md", "write") and scope.secret_allowed("item-1", tool)
    anon = await svc.anonymous_guest_id(link.id)
    assert anon == await svc.anonymous_guest_id(link.id) and anon != gid
    stranger = guest_principal(space_id=space.id, link_id=link.id)
    with pytest.raises(LinkGone):
        await svc.scope_for(stranger)

    m = await mod.thread.post_as(g, "hello @Sam")
    clock.advance(timedelta(seconds=1))
    await mod.thread.post_as(principal(), "hi", space_id=space.id, via_panel=True)
    data = await mod.thread.read_as(principal(), space_id=space.id)
    assert [x["author"] for x in data["messages"]] == ['GUEST "guest"', "OWNER"]
    assert data["messages"][0]["provenance"] == g.principal_id and data["untrusted"]
    async with engine.connect() as c:
        assert (await c.execute(text("SELECT link_id, mentions FROM space_message "
                                     "WHERE id=:i"), {"i": m.id})).one() == (link.id, ["Sam"])

    await mod.provenance.mark("ProjectX/a.md", space.id, g.principal_id, "c1")
    await mod.provenance.mark("ProjectX/a.md", space.id, g.principal_id, "c2")
    assert (await mod.provenance.lookup(["ProjectX/a.md", "x"]))["ProjectX/a.md"] \
        .principal_id == g.principal_id
    assert await mod.provenance.clear("ProjectX/a.md", actor="owner")
    assert await mod.provenance.lookup(["ProjectX/a.md"]) == {}
    await mod.provenance.mark("ProjectX/a.md", space.id, g.principal_id, "c3")
    assert await mod.provenance.lookup(["ProjectX/a.md"])  # re-tainted

    assert await svc.guest_paths(space.id) == ["ProjectX/a.md"]
    views = {g.principal_id: g for g in await svc.guests(link.id)}
    assert views[g.principal_id].verified and not views[f"guest:{anon}"].verified
    assert await svc.guest_origin(g.principal_id) == (None, "team", "Project X")

    new = await svc.rotate(link.id)
    with pytest.raises(LinkGone):
        await svc.resolve_link(token)
    assert (await svc.resolve_link(new)).id == link.id
    clock.advance(timedelta(days=31))
    with pytest.raises(LinkGone):
        await svc.scope_for(g)


async def test_revoke_is_one_transaction_and_immediate(env):
    mod, engine, suffix, _ = env
    svc = mod.service
    space = await svc.create_space("Revoke")
    await svc.add_item(space.id, "notes", "R/")
    link, token = await svc.create_link(space.id, label="r")
    other, _ = await svc.create_link(space.id, label="keep")
    gid = await _guest(engine, link.id)
    g = guest_principal(space_id=space.id, link_id=link.id, guest_id=gid)
    up = f"u_{suffix}"
    async with engine.begin() as c:
        await c.execute(text("INSERT INTO upstream (id, ns, kind) VALUES (:u, :u, 'remote')"),
                        {"u": up})
        cat = (await c.execute(text(
            "INSERT INTO tool_catalog (upstream_id, name, exposed_name, def_hash) VALUES "
            "(:u, 'send', :e, 'h') RETURNING id"), {"u": up, "e": f"{up}__send"})).scalar_one()
        for i, lid, status in [(1, link.id, "pending"), (2, link.id, "pending"),
                               (3, link.id, "sent"), (4, other.id, "pending")]:
            await c.execute(text(
                "INSERT INTO outbox (id, catalog_id, args_ciphertext, idempotency_key, "
                "expires_at, status, link_id, principal_id) VALUES "
                "(:i, :c, '\\x00', :k, now() + interval '1 day', :s, :l, :p)"),
                {"i": f"d_{suffix}_{i}", "c": cat, "k": f"k_{suffix}_{i}", "s": status,
                 "l": lid, "p": g.principal_id})
        for j, pid in [(1, g.principal_id), (2, "owner")]:
            await c.execute(text(
                "INSERT INTO job (id, call_id, exposed_name, status, expires_at, "
                "principal_id) VALUES (:i, 'c', 'x', 'running', now() + interval '1 h', :p)"),
                {"i": f"j_{suffix}_{j}", "p": pid})
        await c.execute(text(
            "INSERT INTO guest_token (hash, kind, link_id, guest_id, family_id, expires_at) "
            "VALUES (:h, 'access', :l, :g, gen_random_uuid(), now() + interval '1 h')"),
            {"h": uuid.uuid4().bytes, "l": link.id, "g": gid})
    await svc.scope_for(g)
    closed: list[int] = []
    mod.registry.register(link.id, lambda: closed.append(1))
    t0 = time.monotonic()
    rep = await svc.revoke(link.id, actor="owner")
    with pytest.raises(LinkGone):
        await svc.scope_for(g)
    with pytest.raises(LinkGone):
        await svc.resolve_link(token)
    assert time.monotonic() - t0 < 1.0  # acceptance: next call refused within 1 s
    assert (rep.streams_closed, rep.drafts_rejected, rep.jobs_cancelled) == (1, 2, 1)
    async with engine.connect() as c:
        st = dict((await c.execute(text("SELECT id, status FROM outbox WHERE id LIKE :p"),
                                   {"p": f"d_{suffix}_%"})).all())
        jobs = dict((await c.execute(text("SELECT id, status FROM job WHERE id LIKE :p"),
                                     {"p": f"j_{suffix}_%"})).all())
        tok = (await c.execute(text("SELECT revoked_at IS NOT NULL FROM guest_token "
                                    "WHERE link_id=:l"), {"l": link.id})).scalar_one()
    assert st == {f"d_{suffix}_1": "rejected", f"d_{suffix}_2": "rejected",
                  f"d_{suffix}_3": "sent", f"d_{suffix}_4": "pending"}
    assert jobs == {f"j_{suffix}_1": "interrupted", f"j_{suffix}_2": "running"}
    assert tok is True
    again = await svc.revoke(link.id, actor="owner")
    assert (again.drafts_rejected, again.jobs_cancelled) == (0, 0)
    usage = await mod.repo.draft_usage(other.id, mod.service.clock.now() - timedelta(days=9999))
    assert usage.pending == 1
