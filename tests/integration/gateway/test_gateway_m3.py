"""WS-Gateway M3 against Postgres + the remote fixture (PLAN M3: -m "m3 and gateway").

Real ``outbox`` rows (sealed args, idempotency, expiry notices), approval by the human
factor (fake authenticator; the page and WebAuthn belong to WS-Approve), and session taint
persisted in ``client_connection``.
"""

import asyncio
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from selfmcp_core.contracts import Approval
from selfmcp_core.contracts.approvals import ApprovalUsed
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator, FakeInbox
from selfmcp_server.gateway.taint import PgTaintTracker
from selfmcp_server.modules.outbox import ApprovalRequired
from selfmcp_server.modules.outbox.service import DraftNotPending

pytestmark = [pytest.mark.m3, pytest.mark.gateway, pytest.mark.integration]


@pytest.fixture
def harness(db_settings, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    monkeypatch.setenv("SELFMCP_OUTBOX_ALLOW_CLI", "false")  # as in prod
    support.write_dev_env(db_settings.data_dir, {})

    def catalog(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))

    def make():
        h = support.Harness(db_settings, extra=[catalog])
        h.passkey = FakeAuthenticator()
        # Slots other M3 workstreams add to ``Services``; the outbox reads them by name.
        h.ctx.services.approvals = FakeApprovals(passkeys=[h.passkey])
        h.ctx.services.inbox = FakeInbox()
        return h

    return make


async def _add(h, url, support):
    ns = "m" + uuid.uuid4().hex[:7]
    await h.registry.add_remote(ns, url, {}, effects={"read": support.READ_TOOLS})
    return ns


async def _approval(h, draft_id):
    token = await h.ctx.services.approvals.approve("draft.approve", draft_id, h.passkey)
    return Approval.from_token(token)


async def _row(h, draft_id):
    async with h.ctx.engine.connect() as conn:
        return (await conn.execute(text("SELECT * FROM outbox WHERE id = :i"),
                                   {"i": draft_id})).mappings().one()


async def test_draft_is_sealed_and_sent_once_with_the_human_factor(harness, remote_fixture_url,
                                                                   support):
    fx = support.remote_fixture()
    marker = uuid.uuid4().hex
    async with harness() as h:
        ns = await _add(h, remote_fixture_url, support)
        me = principal()
        out = await h.dispatcher.dispatch(f"{ns}__send_message",
                                          {"to": "someone", "text": marker}, call_context(me))
        assert out.status == "pending_confirmation"
        assert out.result.structured["approve_url"].endswith(f"/i/{out.draft_id}")
        row = await _row(h, out.draft_id)
        blob = bytes(row["args_ciphertext"]) + bytes(row["preview_ciphertext"])
        assert marker.encode() not in blob
        assert marker not in json.dumps({k: str(v) for k, v in row.items()
                                         if "ciphertext" not in k})
        assert row["exposed_name"] == f"{ns}__send_message" and row["upstream_id"] == f"u_{ns}"
        assert row["def_hash"] and row["key_id"] == "outbox.key"
        assert row["title"] == f"Send via {ns}" and row["tainted"] is False
        ob = h.services.outbox
        assert marker in (await ob.preview(out.draft_id))["args"]

        with pytest.raises(ApprovalRequired):  # no factor: CLI-style approval is refused
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        assert not any(m["text"] == marker for m in fx.SENT)

        approval = await _approval(h, out.draft_id)
        await ob.approve(out.draft_id, approval)
        assert sum(m["text"] == marker for m in fx.SENT) == 1
        with pytest.raises(DraftNotPending):
            await ob.approve(out.draft_id, await _approval(h, out.draft_id))
        row = await _row(h, out.draft_id)
        assert row["status"] == "sent" and row["approval_method"] == "passkey"
        assert row["approval_id"] == approval.token.challenge_id
        assert row["attempts"] == 1 and row["sent_at"] is not None

        # database restored to before the send: neither the token nor the ledger lets it
        # go out again
        async with h.ctx.engine.begin() as conn:
            await conn.execute(text("UPDATE outbox SET status = 'pending' WHERE id = :i"),
                               {"i": out.draft_id})
        with pytest.raises(ApprovalUsed):
            await ob.approve(out.draft_id, approval)
        with pytest.raises(Exception, match="not sent again"):
            await ob.approve(out.draft_id, await _approval(h, out.draft_id))
        assert sum(m["text"] == marker for m in fx.SENT) == 1
        assert (await _row(h, out.draft_id))["result_json"]["code"] == "already_attempted"
        st = await h.dispatcher.draft_status(out.draft_id, me)
        assert st.status == "error"


async def test_concurrent_identical_sends_make_one_draft(harness, remote_fixture_url, support):
    async with harness() as h:
        ns = await _add(h, remote_fixture_url, support)
        me = principal()
        args = {"to": "someone", "text": uuid.uuid4().hex}
        outs = await asyncio.gather(*[
            h.dispatcher.dispatch(f"{ns}__send_message", dict(args), call_context(me))
            for _ in range(6)])
        assert len({o.draft_id for o in outs}) == 1
        other = await h.dispatcher.dispatch(f"{ns}__send_message", dict(args),
                                            call_context(principal()))
        assert other.draft_id != outs[0].draft_id
        async with h.ctx.engine.connect() as conn:
            n = (await conn.execute(text(
                "SELECT count(*) FROM outbox WHERE exposed_name = :n"),
                {"n": f"{ns}__send_message"})).scalar_one()
        assert n == 2


async def test_expiry_job_reminds_then_expires_once(harness, remote_fixture_url, support):
    fx = support.remote_fixture()
    marker = uuid.uuid4().hex
    async with harness() as h:
        ns = await _add(h, remote_fixture_url, support)
        out = await h.dispatcher.dispatch(f"{ns}__send_message",
                                          {"to": "x", "text": marker}, call_context())
        ob = h.services.outbox
        calls: list = []

        class Sink:
            async def draft_expiring(self, draft_id):
                calls.append(("expiring", draft_id))

            async def draft_expired(self, draft_id):
                calls.append(("expired", draft_id))

        ob._notifier = lambda: Sink()
        now = ob.clock.now()
        did = out.draft_id
        assert did not in (await ob.sweep(now)).expiring
        soon = now + timedelta(hours=23, minutes=30)
        assert [d.id for d in await ob.expiring(soon, 3600) if d.id == did] == [did]
        rep1, rep2 = await asyncio.gather(ob.sweep(soon), ob.sweep(soon))  # two processes
        assert (rep1.expiring + rep2.expiring).count(did) == 1
        late = now + timedelta(hours=24, seconds=5)
        rep1, rep2 = await asyncio.gather(ob.sweep(late), ob.sweep(late))
        assert (rep1.expired + rep2.expired).count(did) == 1
        assert [c for c in calls if c[1] == did] == [("expiring", did), ("expired", did)]
        row = await _row(h, did)
        assert row["status"] == "expired" and row["expiring_notified_at"] is not None
        assert row["expired_notified_at"] is not None
        topics = sorted(i.topic for i in await h.ctx.services.inbox.list()
                        if i.body["draft_id"] == did)
        assert topics == ["draft.expired", "draft.expiring"]
        with pytest.raises(DraftNotPending):
            await ob.approve(did, await _approval(h, did))
        assert not any(m["text"] == marker for m in fx.SENT)


async def test_taint_is_persisted_and_holds_calls_after_a_restart(harness, remote_fixture_url,
                                                                 support):
    async with harness() as h:
        ns = await _add(h, remote_fixture_url, support)
        conn_id = uuid.uuid4()
        async with h.ctx.engine.begin() as conn:
            await conn.execute(text(
                "INSERT INTO client_connection (id, label, family, mode) "
                "VALUES (:i, 'm3 test', 'other', 'compact')"), {"i": conn_id})
            await conn.execute(text(
                "UPDATE tool_catalog SET sensitive_output = true WHERE exposed_name = :n"),
                {"n": f"{ns}__whoami"})
        me = principal(connection_id=conn_id)
        out = await h.dispatcher.dispatch(f"{ns}__echo", {"text": "a"}, call_context(me))
        assert out.status == "ok" and not out.tainted
        out = await h.dispatcher.dispatch(f"{ns}__whoami", {}, call_context(me))
        assert out.status == "ok" and out.tainted
        async with h.ctx.engine.connect() as conn:
            until, reason = (await conn.execute(text(
                "SELECT tainted_until, taint_reason FROM client_connection WHERE id = :i"),
                {"i": conn_id})).one()
        assert reason == "sensitive_output"
        assert timedelta(minutes=9) < until - h.ctx.clock.now() <= timedelta(minutes=10)

        # "restart": a tracker with empty memory reads the row
        fresh = PgTaintTracker(lambda: h.ctx.engine, clock=h.ctx.clock)
        h.dispatcher.deps.taint = lambda: fresh
        out = await h.dispatcher.dispatch(f"{ns}__echo", {"text": "b"}, call_context(me))
        assert out.status == "pending_confirmation"  # a remote server is on the network
        row = await _row(h, out.draft_id)
        assert row["tainted"] is True and row["title"] == f"Confirm a call to {ns}"
        other = await h.dispatcher.dispatch(f"{ns}__echo", {"text": "c"},
                                            call_context(principal()))
        assert other.status == "ok"

        ob = h.services.outbox
        await ob.approve(out.draft_id, await _approval(h, out.draft_id))
        st = await h.dispatcher.draft_status(out.draft_id, me)
        assert st.status == "ok" and "b" in st.result.content[0]["text"]

        await fresh.clear(conn_id)  # owner clears it in the panel
        async with h.ctx.engine.connect() as conn:
            assert (await conn.execute(text(
                "SELECT tainted_until FROM client_connection WHERE id = :i"),
                {"i": conn_id})).scalar_one() is None
        out = await h.dispatcher.dispatch(f"{ns}__echo", {"text": "d"}, call_context(me))
        assert out.status == "ok"


# ------------------------------------------------------------------ the assembled app

WORDS = " ".join(["correct", "horse", "battery", "staple"])  # not a secret: a test login


async def _page_form(http, draft_id):
    import re

    page = await http.get(f"/i/{draft_id}")
    assert page.status_code == 200, page.text
    fields = dict(re.findall(r'<input type="hidden" name="(challenge|csrf)" value="([^"]+)"',
                             page.text))
    assert set(fields) == {"challenge", "csrf"}
    return page.text, fields


@pytest.mark.parametrize("env", ["prod"])
async def test_shipped_app_sends_a_draft_approved_on_its_page(
        db_settings, monkeypatch, support, remote_fixture_url, env):
    """``create_app()`` with the shipped module list in the prod profile, nothing assigned
    by hand: a send becomes a draft with an approve link, the CLI path is refused, and the
    owner's authenticator code on ``/i/<id>`` sends it exactly once. A revoked connection's
    draft is not sent even with a valid code."""
    import httpx
    import pyotp

    from selfmcp_server.app import create_app
    from selfmcp_server.auth import get_service

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    monkeypatch.setenv("SELFMCP_OUTBOX_ALLOW_CLI", "1")  # ignored in prod
    monkeypatch.setenv("SELFMCP_AUTH_ARGON2_MEMORY_KIB", "1024")
    monkeypatch.setenv("SELFMCP_AUTH_ARGON2_TIME_COST", "1")
    support.write_dev_env(db_settings.data_dir, {})
    base = "https://hub.test"
    settings = db_settings.model_copy(update={"env": env, "public_url": base})
    fx = support.remote_fixture()
    app = create_app(settings)  # DEFAULT_MODULES
    ctx = app.state.ctx
    assert "selfmcp_server.modules.approvals" in ctx.registered
    async with app.router.lifespan_context(app):
        async with ctx.engine.begin() as conn:
            await conn.execute(text(
                "TRUNCATE token, auth_code, client_connection, oauth_client, owner, "
                "auth_event, approval RESTART IDENTITY CASCADE"))
        auth = get_service(ctx)
        owner, _uri = await auth.owner.bootstrap("owner", WORDS)
        totp = pyotp.TOTP(auth.owner.totp_secret(owner))
        issued = await auth.create_static_token(label="it", preset="full")
        me = auth.principal(await auth.lookup(issued.token))
        from selfmcp_server.modules.permissions import Policy

        # the draft flow is the owner's "ask" setting since ADR 0096 (default: full access)
        ctx.services.permissions.set(Policy("balanced"))
        ns = "s" + uuid.uuid4().hex[:7]
        await ctx.services.upstreams.add_remote(ns, remote_fixture_url, {},
                                                effects={"read": support.READ_TOOLS})
        marker = uuid.uuid4().hex
        out = await ctx.services.dispatcher.dispatch(
            f"{ns}__send_message", {"to": "someone", "text": "x" * 900 + marker},
            call_context(me))
        assert out.status == "pending_confirmation"
        assert out.result.structured["approve_url"] == f"{base}/i/{out.draft_id}"
        ob = ctx.services.outbox
        with pytest.raises(ApprovalRequired):
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        # the stored preview shows the whole message, past the old 600-character cut
        assert marker in (await ob.preview(out.draft_id))["args"]

        same = {"Origin": base, "Sec-Fetch-Site": "same-origin"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base) as http:
            body, form = await _page_form(http, out.draft_id)
            assert "Send via" in body
            bare = await http.post(f"/i/{out.draft_id}", headers=same,
                                   data={**form, "decision": "approve"})
            assert bare.status_code == 400  # pressing the button proves nothing
            assert (await ob.get(out.draft_id)).status == "pending"
            done = await http.post(f"/i/{out.draft_id}", headers=same,
                                   data={**form, "decision": "approve", "totp": totp.now()})
            assert done.status_code == 200 and "Sent." in done.text, done.text
            assert sum(marker in m["text"] for m in fx.SENT) == 1
            row = await _row_of(ctx, out.draft_id)
            assert row["status"] == "sent" and row["approval_method"] == "totp"
            assert row["approval_id"] is not None

            # a draft left behind by a revoked connection never goes out
            m2 = uuid.uuid4().hex
            out2 = await ctx.services.dispatcher.dispatch(
                f"{ns}__send_message", {"to": "someone", "text": m2}, call_context(me))
            assert await auth.revoke_connection(me.connection_id)
            totp_next = pyotp.TOTP(auth.owner.totp_secret(owner))
            _, form2 = await _page_form(http, out2.draft_id)
            late = await http.post(f"/i/{out2.draft_id}", headers=same, data={
                **form2, "decision": "approve",
                "totp": totp_next.at(ob.clock.now().timestamp() + 30)})
            assert "Sent." not in late.text
            row2 = await _row_of(ctx, out2.draft_id)
            assert row2["status"] == "rejected"
            assert row2["result_json"]["code"] == "connection_revoked"
            assert not any(m2 in m["text"] for m in fx.SENT)

        # expiry notices land in the Inbox the module list provides
        m3 = uuid.uuid4().hex
        other = auth.principal(await auth.lookup(
            (await auth.create_static_token(label="it2", preset="full")).token))
        out3 = await ctx.services.dispatcher.dispatch(
            f"{ns}__send_message", {"to": "someone", "text": m3}, call_context(other))
        await ob.sweep(ob.clock.now() + timedelta(hours=25))
        notices = await ctx.services.inbox.list(kinds=["notice"])
        assert any(n.topic == "draft.expired" and n.body["draft_id"] == out3.draft_id
                   for n in notices)
        await ctx.services.dispatcher.drain_notices()


async def _row_of(ctx, draft_id):
    async with ctx.engine.connect() as conn:
        return (await conn.execute(text("SELECT * FROM outbox WHERE id = :i"),
                                   {"i": draft_id})).mappings().one()


async def test_pg_catalog_carries_sensitive_output_raise_only(db_settings):
    """The real Postgres catalog store: the column is written, read back, and a re-list
    that drops the hint does not lower it."""
    from selfmcp_core.db.engine import create_engine, session_factory
    from selfmcp_core.testing.fakes import tool_def
    from selfmcp_server.catalog.store import PgCatalogStore

    engine = create_engine(db_settings)
    try:
        store = PgCatalogStore(session_factory(engine))
        ns = "c" + uuid.uuid4().hex[:7]
        uid = f"u_{ns}"
        await store.sync_upstream(uid, ns, [
            tool_def("read", "Read a letter", sensitive_output=True),
            tool_def("labels", "List labels")], kind="remote")
        read = await store.get(f"{ns}__read")
        assert read.sensitive_output and not (await store.get(f"{ns}__labels")).sensitive_output
        diff = await store.sync_upstream(uid, ns, [tool_def("read", "Read a letter"),
                                                   tool_def("labels", "List labels")],
                                         kind="remote")
        assert diff.changed == [f"{ns}__read"]  # dropping the hint is a definition change
        store.invalidate()
        # held as ``changed`` (M4 pinning) until the owner releases it; raised either way
        assert await store.get(f"{ns}__read") is None
        from datetime import UTC, datetime, timedelta

        from selfmcp_core.contracts.approvals import ApprovalTarget, ApprovalToken
        from selfmcp_server.catalog.core import RELEASE_ACTION, release_target

        d = await store.hold_detail(f"{ns}__read")
        now = datetime.now(UTC)
        token = ApprovalToken("ch_1", RELEASE_ACTION,  # type: ignore[arg-type]
                              ApprovalTarget.of(release_target(f"{ns}__read", d.def_hash)),
                              "totp", b"n" * 16, now, now + timedelta(minutes=5))
        assert await store.release_tool(f"{ns}__read", actor="owner", approval=token)
        assert (await store.get(f"{ns}__read")).sensitive_output  # and it stays raised
    finally:
        await engine.dispose()
