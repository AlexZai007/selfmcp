"""Session taint and the split scope gate in the dispatcher (PLAN M3 WS-Gateway).

In-memory stores, static providers standing in for builtins and connector instances.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import Approval, ToolResult
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import (
    FakeCatalogStore,
    StaticToolProvider,
    call_context,
    guest,
    principal,
    tool_def,
)
from selfmcp_server.auth import scopes as sc
from selfmcp_server.gateway import taint as rules
from selfmcp_server.gateway.taint import MemoryTaintTracker
from selfmcp_server.tiering.visibility import can_see

pytestmark = [pytest.mark.m3]


def _provider(ns: str, tools, calls: list, *, kind="connector", trust=None, egress=None,
              title=None, structured=None) -> StaticToolProvider:
    async def handler(args, ctx, _ns=ns):
        calls.append((_ns, args))
        return ToolResult.text(f"{_ns} ok", structured=structured)

    prov = StaticToolProvider(ns, tools, kind=kind,
                              handlers={t.name: handler for t in tools})
    if trust is not None:
        prov.trust = trust
    if egress is not None:
        prov.egress = egress
    if title is not None:
        prov.title = title
    return prov


@pytest.fixture
def env(tmp_path, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    settings = Settings(env="test", use_fakes=False, data_dir=tmp_path / "data",
                        log_json=False)
    calls: list = []
    rw = [tool_def("read", effect="read"), tool_def("write", effect="write")]
    providers = [
        _provider("mail", [tool_def("inbox", effect="read", sensitive_output=True),
                           tool_def("labels", effect="read"),
                           tool_def("flag", effect="write"),
                           tool_def("send", effect="send")], calls,
                  trust="first_party", egress="allow", title="Mail (work)"),
        _provider("comm", rw, calls, trust="community", egress="public"),
        _provider("offline", rw, calls, trust="user", egress="none"),
        _provider("legacy", rw, calls, kind="remote"),
        _provider("notes", [tool_def("read", effect="read"), tool_def("write", effect="write")],
                  calls, kind="builtin"),
        _provider("diary", [tool_def("read", effect="read")], calls, kind="builtin",
                  structured={"hits": [{"path": "Health/a.md", "sensitive": True}]}),
        _provider("vault", [tool_def("reveal", effect="read")], calls, kind="builtin"),
        _provider("connectors", [tool_def("write_file", effect="write"),
                                 tool_def("list", effect="read")], calls, kind="builtin"),
    ]

    def builtin(ctx):
        for p in providers:
            ctx.add_builtin_provider(p)

    catalog = FakeCatalogStore()
    h = support.Harness(settings, extra=[builtin], services={"catalog": catalog})
    h.calls = calls
    h.catalog = catalog
    h.clock = FrozenClock()
    h.taint = MemoryTaintTracker(clock=h.clock)
    return h


async def _start(h):
    h.dispatcher.deps.taint = lambda: h.taint
    assert h.catalog.entries["mail__inbox"].sensitive_output  # carried from the ToolDef
    return h


async def test_sensitive_read_taints_and_holds_what_could_carry_data_out(env):
    async with env as h:
        await _start(h)
        me = principal()
        ctx = lambda: call_context(me)  # noqa: E731
        d = h.dispatcher

        out = await d.dispatch("comm__read", {}, ctx())
        assert out.status == "ok" and not out.tainted  # untainted: reads just run
        out = await d.dispatch("mail__inbox", {}, ctx())
        assert out.status == "ok" and out.tainted
        assert await h.taint.tainted(me.connection_id) == "sensitive_output"

        ran = len(h.calls)
        held = {}
        for name in ("comm__read", "comm__write", "legacy__read", "offline__write",
                     "mail__flag", "connectors__write_file"):
            out = await d.dispatch(name, {"x": name}, ctx())
            assert out.status == "pending_confirmation" and out.draft_id, name
            assert out.result.content[0]["text"].startswith("NOT DONE YET"), name
            held[name] = out.draft_id
        assert len(h.calls) == ran  # nothing ran

        for name in ("offline__read", "mail__labels", "notes__read", "notes__write",
                     "connectors__list"):
            out = await d.dispatch(name, {}, ctx())
            assert out.status == "ok", name

        ob = h.services.outbox
        draft = await ob.get(held["comm__read"])
        assert draft.tainted and draft.title == "Confirm a call to comm"
        assert (await ob.get(held["mail__flag"])).title == "Confirm a call to Mail (work)"
        out = await d.dispatch("mail__send", {"text": "hi"}, ctx())  # a send is a send
        sent = await ob.get(out.draft_id)
        # still a send; the flag makes the approve page warn about the tainted session
        assert sent.tainted and sent.title == "Send via Mail (work)"
        assert out.result.content[0]["text"].startswith("NOT SENT YET")

        # the owner approves the held read: it runs once, with the stored arguments
        await ob.approve(held["comm__read"], Approval("cli", "owner-cli", ob.clock.now()))
        assert h.calls[-1] == ("comm", {"x": "comm__read"})
        st = await d.draft_status(held["comm__read"], me)
        assert st.status == "ok"

        # another connection is not affected
        out = await d.dispatch("comm__read", {}, call_context(principal()))
        assert out.status == "ok"

        # ten minutes later the taint is gone
        h.clock.advance(timedelta(minutes=10, seconds=1))
        assert await h.taint.tainted(me.connection_id) is None
        assert (await d.dispatch("comm__write", {}, ctx())).status == "ok"


async def test_each_sensitive_read_extends_the_taint(env):
    async with env as h:
        await _start(h)
        me = principal()
        await h.dispatcher.dispatch("mail__inbox", {}, call_context(me))
        h.clock.advance(timedelta(minutes=8))
        await h.dispatcher.dispatch("mail__inbox", {}, call_context(me))
        h.clock.advance(timedelta(minutes=8))
        assert await h.taint.tainted(me.connection_id) == "sensitive_output"
        await h.taint.clear(me.connection_id)  # owner action in the panel
        assert (await h.dispatcher.dispatch("comm__write", {}, call_context(me))).status == "ok"


@pytest.mark.parametrize("tool", ["vault__reveal", "diary__read"])
async def test_builtin_sources_of_taint(env, tool):
    async with env as h:
        await _start(h)
        me = principal()
        out = await h.dispatcher.dispatch(tool, {}, call_context(me))
        assert out.status == "ok" and out.tainted
        out = await h.dispatcher.dispatch("comm__read", {}, call_context(me))
        assert out.status == "pending_confirmation"


async def test_connector_result_cannot_untaint_or_fake_the_builtin_flag(env):
    """Only core decides: a connector's own ``sensitive`` flag is not a builtin's, and a
    failed sensitive call returned nothing, so it does not taint."""
    comm = rules.source(env.catalog.entries.get("x") or _entry(), _Prov("connector"),
                        ToolResult.text("x", structured={"sensitive": True}))
    assert comm is None
    assert rules.source(_entry(sensitive=True), _Prov("connector"), None) == "sensitive_output"


class _Prov:
    def __init__(self, kind, trust=None, egress=None):
        self.kind = kind
        if trust:
            self.trust = trust
        if egress:
            self.egress = egress


def _entry(effect="read", ns="x", name="t", sensitive=False):
    e = FakeCatalogStore().add_entry(ns, tool_def(name, effect=effect))
    e.sensitive_output = sensitive
    return e


@pytest.mark.parametrize(("effect", "prov", "held"), [
    ("send", _Prov("builtin"), True),
    ("read", _Prov("builtin"), False),
    ("write", _Prov("builtin"), False),
    ("write", _Prov("connector", "first_party", "none"), True),
    ("read", _Prov("connector", "first_party", "public"), False),
    ("read", _Prov("connector", "curated", "allow"), False),
    ("read", _Prov("connector", "community", "allow"), True),
    ("read", _Prov("connector", "ai", "public"), True),
    ("read", _Prov("connector", "user"), True),          # egress unknown: no benefit of doubt
    ("read", _Prov("connector", "user", "none"), False),
    ("read", _Prov("remote"), True),                     # M1 remote upstream
    ("read", None, False),
    ("write", None, True),
])
def test_must_draft_table(effect, prov, held):
    assert rules.must_draft(_entry(effect), prov) is held


def test_scaffold_writes_count_as_send_under_taint():
    b = _Prov("builtin")
    assert rules.must_draft(_entry("write", "connectors", "scaffold"), b)
    assert rules.must_draft(_entry("write", "connectors", "write_file"), b)
    assert not rules.must_draft(_entry("write", "connectors", "test"), b)


async def test_guests_and_untracked_setups(env):
    async with env as h:
        await _start(h)
        g = guest(scopes=frozenset({"mcp"}))
        out = await h.dispatcher.dispatch("mail__inbox", {}, call_context(g))
        assert out.status == "denied" and h.taint.marks == {}
        h.dispatcher.deps.taint = lambda: None  # tracking off: calls behave as in M2
        me = principal()
        out = await h.dispatcher.dispatch("mail__inbox", {}, call_context(me))
        assert out.status == "ok" and not out.tainted


async def test_default_wiring_tracks_taint(env):
    """Without any override the gateway brings its own tracker (10 min)."""
    async with env as h:
        me = principal()
        assert (await h.dispatcher.dispatch("mail__inbox", {}, call_context(me))).tainted
        tracker = h.dispatcher.deps.taint()
        assert tracker.ttl == timedelta(minutes=10)
        assert await tracker.tainted(me.connection_id) == "sensitive_output"
        out = await h.dispatcher.dispatch("comm__write", {}, call_context(me))
        assert out.status == "pending_confirmation"
        tracker2 = h.dispatcher.deps.taint()
        assert tracker2 is tracker
        # a ``taint`` slot provided by another module wins
        other = MemoryTaintTracker()
        h.ctx.services.taint = other
        assert h.dispatcher.deps.taint() is other


# ---------------------------------------------------------------- scopes

async def test_sensitive_tools_need_msg_read(env):
    async with env as h:
        await _start(h)
        ro = principal(scopes=sc.preset_scopes("read-only"))
        entry = h.catalog.entries["mail__inbox"]
        assert not can_see(ro, entry) and can_see(ro, h.catalog.entries["mail__labels"])
        out = await h.dispatcher.dispatch("mail__inbox", {}, call_context(ro))
        assert out.status == "denied"
        err = out.result.structured["error"]
        assert err["code"] == "insufficient_scope" and err["missing_scope"] == "msg:read"
        assert "panel -> Connections" in out.result.content[0]["text"]
        assert h.calls == [] and h.taint.marks == {}

        reader = principal(scopes=sc.custom_scopes(["tools:read", "msg:read"]))
        assert can_see(reader, entry)
        out = await h.dispatcher.dispatch("mail__inbox", {}, call_context(reader))
        assert out.status == "ok" and out.tainted
        out = await h.dispatcher.dispatch("mail__flag", {}, call_context(reader))
        assert out.status == "denied"
        assert out.result.structured["error"]["missing_scope"] == "tools"
        out = await h.dispatcher.dispatch("mail__send", {}, call_context(reader))
        assert out.result.structured["error"]["missing_scopes"] == ["tools", "send"]


async def test_tool_scopes_and_hidden_tools_say_nothing(env):
    async with env as h:
        await _start(h)
        reveal = h.catalog.entries["vault__reveal"]
        assert sc.needs_of(reveal).tool == "vault_reveal"
        tools_only = principal(scopes=frozenset({"tools"}))
        assert not can_see(tools_only, reveal)
        out = await h.dispatcher.dispatch("vault__reveal", {}, call_context(tools_only))
        assert out.result.structured["error"]["missing_scope"] == "vault:reveal"
        assert can_see(principal(scopes=frozenset({"tools", "vault:reveal"})), reveal)
        wf = h.catalog.entries["connectors__write_file"]
        assert sc.entry_missing(tools_only, wf) == ("connectors:write",)
        assert can_see(principal(scopes=sc.PRESETS["full"]), wf)

        # outside the allow-list or as a guest: the bare answer, no scope named
        fenced = replace(principal(scopes=frozenset({"tools:read"})),
                         upstream_allow=frozenset({"notes"}))
        for p in (fenced, guest(scopes=frozenset({"mcp"}))):
            out = await h.dispatcher.dispatch("mail__inbox", {}, call_context(p))
            assert out.status == "denied"
            assert "missing_scope" not in out.result.structured["error"]
        assert (await h.dispatcher.dispatch("notes__read", {}, call_context(fenced))
                ).status == "ok"
        by_id = replace(principal(), upstream_allow=frozenset({"u_comm"}))
        assert (await h.dispatcher.dispatch("comm__read", {}, call_context(by_id))
                ).status == "ok"
        assert (await h.dispatcher.dispatch("notes__read", {}, call_context(by_id))
                ).status == "denied"


def test_consent_presets_and_custom():
    assert sc.CONSENT_PRESETS == ("full", "read-only", "custom")
    assert sc.consent_scopes("read-only") == {"notes:read", "tools:read"}
    full = sc.consent_scopes("full")
    assert "mcp" in full and "connectors:write" in full and "admin" not in full
    assert "device:facts" not in full
    assert sc.consent_scopes("custom", ["tools:read", " msg:read "]) == {"tools:read",
                                                                         "msg:read"}
    for bad in ([], ["mcp"], ["admin"], ["device:facts"], ["tools", "root"]):
        with pytest.raises(sc.ScopeError):
            sc.consent_scopes("custom", bad)
    with pytest.raises(sc.ScopeError):
        sc.consent_scopes("root")
    assert {s for s, _ in sc.CUSTOM_CHOICES} <= set(sc.GRANULAR)
    assert sc.preset_of(sc.PRESETS["full"]) == "full"
    assert sc.preset_of({"tools:read"}) == "custom"
    # a custom grant is still narrowed by what the client asked for
    assert sc.grant(sc.custom_scopes(["tools:read", "send"]),
                    sc.parse("tools:read notes:read")) == {"tools:read"}


def test_parse_upstream_allow():
    assert sc.parse_upstream_allow(None) is None and sc.parse_upstream_allow("  ") is None
    assert sc.parse_upstream_allow("notes, u_mail  notes") == ["notes", "u_mail"]
    assert sc.parse_upstream_allow(["b", "a", ""]) == ["a", "b"]
    with pytest.raises(sc.ScopeError):
        sc.parse_upstream_allow("x" * 81)
    with pytest.raises(sc.ScopeError):
        sc.parse_upstream_allow([f"n{i}" for i in range(65)])


async def test_approved_draft_is_pinned_to_the_definition(env):
    """The owner approved arguments for one tool definition (catalog id + def hash)."""
    async with env as h:
        await _start(h)
        me = principal()
        out = await h.dispatcher.dispatch("mail__send", {"text": "v1"}, call_context(me))
        entry = h.catalog.entries["mail__send"]
        entry.def_hash = "0" * 64  # same row, redefined upstream
        ob = h.services.outbox
        with pytest.raises(Exception, match="changed since the draft"):
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        st = await h.dispatcher.draft_status(out.draft_id, me)
        assert st.status == "error" and st.result.structured["result"]["code"] == "tool_changed"
        assert not any(c[0] == "mail" for c in h.calls)


async def test_model_retry_gets_the_same_draft(env):
    async with env as h:
        await _start(h)
        me = principal()
        a = await h.dispatcher.dispatch("mail__send", {"text": "hi"}, call_context(me))
        b = await h.dispatcher.dispatch("mail__send", {"text": "hi"}, call_context(me))
        assert a.draft_id == b.draft_id
        marker = uuid.uuid4().hex
        c = await h.dispatcher.dispatch("mail__send", {"text": marker}, call_context(me))
        assert c.draft_id != a.draft_id
        assert marker not in json.dumps(c.result.structured)


async def test_prod_profile_refuses_cli_approval(tmp_path, monkeypatch, support):
    from selfmcp_server.modules.outbox import ApprovalRequired

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    calls: list = []
    prov = _provider("mail", [tool_def("send", effect="send")], calls, kind="builtin")
    settings = Settings(env="prod", use_fakes=False, data_dir=tmp_path / "data",
                        log_json=False, public_url="https://hub.example")
    h = support.Harness(settings, extra=[lambda ctx: ctx.add_builtin_provider(prov)],
                        services={"catalog": FakeCatalogStore()})
    async with h:
        out = await h.dispatcher.dispatch("mail__send", {"text": "x"}, call_context())
        ob = h.services.outbox
        text = out.result.content[0]["text"]  # no page: never name a CLI prod refuses
        assert "selfmcp outbox approve" not in text and "not available" in text
        assert out.result.structured["approvable"] is False
        with pytest.raises(ApprovalRequired):
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        assert calls == []
        # with an approvals service provided the result carries the approve link instead
        from selfmcp_core.testing.m3_fakes import FakeApprovals, FakeAuthenticator

        key = FakeAuthenticator()
        h.ctx.services.approvals = FakeApprovals(passkeys=[key])
        out = await h.dispatcher.dispatch("mail__send", {"text": "y"}, call_context())
        url = out.result.structured["approve_url"]
        assert url == f"https://hub.example/i/{out.draft_id}"
        assert url in out.result.content[0]["text"]
        token = await h.ctx.services.approvals.approve("draft.approve", out.draft_id, key)
        await ob.approve(out.draft_id, Approval.from_token(token))
        assert calls == [("mail", {"text": "y"})]


# ---------------------------------------------------------------- taint at the edges

async def test_too_large_sensitive_result_still_taints(env):
    """The too-large replacement drops ``sensitive: true`` but keeps a preview of the text:
    the session is judged on the raw result."""
    async with env as h:
        await _start(h)
        diary = h.registry.provider("u_diary")

        async def big(args, ctx):
            return ToolResult.text("private " * 5000, structured={"sensitive": True})

        diary._handlers["read"] = big
        h.dispatcher.max_result_bytes = 2000
        me = principal()
        out = await h.dispatcher.dispatch("diary__read", {}, call_context(me))
        assert out.result.structured["too_large"] is True and out.tainted
        assert await h.taint.tainted(me.connection_id) == "sensitive_output"


async def test_slow_sensitive_builtin_taints_when_its_job_finishes(env):
    import asyncio

    async with env as h:
        await _start(h)
        gate = asyncio.Event()

        async def slow(args, ctx):
            await gate.wait()
            return ToolResult.text("a note", structured={"sensitive": True})

        h.registry.provider("u_diary")._handlers["read"] = slow
        h.dispatcher.jobs.soft_deadline_s = 0.05
        me = principal()
        out = await h.dispatcher.dispatch("diary__read", {}, call_context(me))
        assert out.status == "running" and not out.tainted  # nothing is known yet
        assert await h.taint.tainted(me.connection_id) is None
        gate.set()
        await h.dispatcher.jobs.wait_all()
        await h.dispatcher.drain_notices()
        assert await h.taint.tainted(me.connection_id) == "sensitive_output"


async def test_result_of_an_approved_held_read_taints_again(env):
    """The owner approved a read that was held by taint; its result reaches the model
    through ``status`` after the first taint lapsed. The session is tainted again."""
    async with env as h:
        await _start(h)
        me = principal()
        await h.dispatcher.dispatch("mail__inbox", {}, call_context(me))
        out = await h.dispatcher.dispatch("comm__read", {"q": 1}, call_context(me))
        assert out.status == "pending_confirmation"
        ob = h.services.outbox
        await ob.approve(out.draft_id, Approval("cli", "o", ob.clock.now()))
        h.clock.advance(timedelta(minutes=11))
        assert await h.taint.tainted(me.connection_id) is None
        st = await h.dispatcher.draft_status(out.draft_id, me)
        assert st.result.content[0]["text"].startswith("SENT")
        assert await h.taint.tainted(me.connection_id) == "untrusted_content"


def test_grant_gives_a_narrower_scope_the_owner_covered():
    allowed = sc.custom_scopes({"tools", "notes:write"})
    assert sc.grant(allowed, frozenset({"tools:read"})) == {"tools:read"}
    assert sc.grant(allowed, frozenset({"notes:read", "send"})) == {"notes:read"}
    with pytest.raises(sc.ScopeError):
        sc.grant(allowed, frozenset({"send"}))
    with pytest.raises(sc.ScopeError):  # nothing implies admin, whatever is asked
        sc.grant(allowed, frozenset({"admin"}))
    assert sc.grant(frozenset({"mcp"}), frozenset({"tools:read"})) == {"tools:read"}


async def test_owner_tool_calls_keep_the_vault_awake(env, monkeypatch):
    """ARCH §6.3: activity = a tool call of the owner. The gateway pings vaultd through
    the vault module (throttled), and a guest's call is not owner activity."""
    from types import SimpleNamespace

    import selfmcp_server.gateway as gw

    async with env as h:
        touched: list[int] = []

        async def touch() -> None:
            touched.append(1)

        h.ctx.vault_module = SimpleNamespace(secrets=SimpleNamespace(touch=touch))
        d = h.dispatcher
        await d.dispatch("notes__read", {}, call_context(principal()))
        await d.dispatch("notes__read", {}, call_context(principal()))
        assert len(touched) == 1  # one ping per burst of calls
        monkeypatch.setattr(gw, "TOUCH_EVERY_S", 0.0)
        guest = principal(kind="guest", guest_id=uuid.uuid4())
        await d.dispatch("notes__read", {}, call_context(guest))
        assert len(touched) == 1
        await d.dispatch("notes__read", {}, call_context(principal()))
        assert len(touched) == 2


async def test_only_resolved_and_permitted_calls_touch_the_vault(env, monkeypatch):
    """M3 final review, minor 4: a guessed tool name, a held tool or a refused scope is not
    owner activity; Home sees which connection last kept the vault awake."""
    from types import SimpleNamespace

    import selfmcp_server.gateway as gw
    from selfmcp_server.modules.vault.activity import KeepAwake

    monkeypatch.setattr(gw, "TOUCH_EVERY_S", 0.0)
    async with env as h:
        touched: list[int] = []

        async def touch() -> None:
            touched.append(1)

        awake = KeepAwake()
        real = getattr(h.ctx, "vault_module", None)  # the outbox seals drafts with its client
        h.ctx.vault_module = SimpleNamespace(secrets=SimpleNamespace(touch=touch),
                                             awake=awake, client=getattr(real, "client", None))
        d = h.dispatcher
        narrow = principal(scopes=frozenset({"tools:read"}), label="Narrow")
        out = await d.dispatch("no_such_tool_at_all", {}, call_context(principal()))
        assert out.status == "hallucinated" and touched == []
        out = await d.dispatch("notes__write", {}, call_context(narrow))
        assert out.status == "denied" and touched == []
        out = await d.dispatch("notes__read", {"k": {"$secret": "x/y"}}, call_context(narrow))
        assert out.status == "denied" and touched == []
        h.catalog.entries["comm__read"].status = "quarantined"
        h.catalog.get = lambda name: _entry_any(h.catalog, name)
        out = await d.dispatch("comm__read", {}, call_context(principal()))
        assert out.status == "quarantined" and touched == [] and awake.recent() == []
        out = await d.dispatch("mail__send", {"to": "a"}, call_context(principal()))
        assert out.status == "pending_confirmation" and touched == []  # a draft ran nothing

        owner = principal(label="Laptop client")
        out = await d.dispatch("notes__read", {}, call_context(owner))
        assert out.status == "ok" and touched == [1]
        h.clock.advance(timedelta(minutes=1))
        out = await d.dispatch("notes__read", {}, call_context(narrow))
        assert out.status == "ok" and touched == [1, 1]
        got = awake.recent()
        assert [a.label for a in got] == ["Narrow", "Laptop client"]
        assert got[0].connection_id == narrow.connection_id


async def _entry_any(catalog, name):
    return catalog.entries.get(name)


def test_thread_posts_guests_read_count_as_send_under_taint():
    # ADR 0091: an owner post to a space thread leaves the server (guests read it)
    b = _Prov("builtin")
    assert rules.must_draft(_entry("write", "spaces", "spaces_thread_post"), b)
    assert not rules.must_draft(_entry("read", "spaces", "spaces_thread_read"), b)


async def test_finished_job_status_is_not_overwritten():
    # G22: a job a revoke (or restart) marked interrupted keeps that status
    from datetime import UTC, datetime, timedelta

    from selfmcp_server.gateway.store import JobRecord, MemoryGatewayStore

    store = MemoryGatewayStore()
    now = datetime.now(UTC)
    await store.create_job(JobRecord("j1", "c", "x", None, "running", now,
                                     now + timedelta(hours=1), principal_id="guest:g"))
    store.jobs["j1"].status = "interrupted"
    await store.finish_job("j1", "ok", result={"late": True}, error=None, finished_at=now)
    got = await store.get_job("j1")
    assert got is not None and got.status == "interrupted" and got.result is None
    assert got.principal_id == "guest:g"
