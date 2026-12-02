from datetime import UTC, datetime, timedelta

import pytest

from selfmcp_core.contracts import CallRecord, SecretNotAllowed, SecretNotFound, VaultLocked
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.fakes import (
    DictSecretResolver,
    FakeServices,
    StaticToolProvider,
    call_context,
    principal,
    tool_def,
)


async def test_catalog_sync_diff_and_events():
    f = FakeServices.build()
    sub = f.events.subscribe("catalog_changed")
    d1 = await f.catalog.sync_upstream("u_rf", "rf", [tool_def("echo"), tool_def("add")])
    assert sorted(d1.added) == ["rf__add", "rf__echo"] and d1.version == 1
    assert sub.queue.get_nowait() == 1
    d2 = await f.catalog.sync_upstream("u_rf", "rf", [tool_def("echo", "changed")])
    assert d2.changed == ["rf__echo"] and d2.gone == ["rf__add"]
    assert await f.catalog.get("rf__add") is None
    d3 = await f.catalog.sync_upstream("u_rf", "rf", [tool_def("echo", "changed")])
    assert d3.is_empty and d3.version == 2


async def test_resolve_kinds():
    f = FakeServices.build()
    await f.catalog.sync_upstream("u_m", "media", [tool_def("veo_create"), tool_def("img_run")])
    assert (await f.catalog.resolve("media__veo_create")).how == "exact"
    assert (await f.catalog.resolve("veo_create")).how == "native"
    assert (await f.catalog.resolve("mcp__self__media__veo_create")).how == "suffix"
    assert (await f.catalog.resolve("media__veo_creat")).how == "fuzzy"
    assert (await f.catalog.resolve("nothing_like_it")).entry is None


async def test_search_and_view():
    f = FakeServices.build()
    f.catalog.add_entry("media", tool_def("veo_create", "make clips"), tags_en=["video"],
                        pinned=True)
    f.catalog.add_entry("crm", tool_def("upsert_contact", "save a contact"))
    hits = await f.catalog.search("video")
    assert [h.entry.exposed_name for h in hits] == ["media__veo_create"]
    assert hits[0].schema_inline is not None and hits[0].direct
    compact = await f.tiering.view(principal(mode="compact"))
    full = await f.tiering.view(principal(mode="full"))
    names = [t["name"] for t in compact.tools]
    assert names[:7] == ["overview", "search_tools", "get_tool", "call_tool", "connect",
                         "status", "get_skill"]
    assert "media__veo_create" in names and "crm__upsert_contact" not in names
    assert "crm__upsert_contact" in [t["name"] for t in full.tools]
    assert "crm" in await f.catalog.capability_map()


async def test_dispatch_routes_send_to_outbox_and_read_to_provider():
    f = FakeServices.build()
    prov = StaticToolProvider("rf", [tool_def("echo"), tool_def("send_message", effect=None)])
    f.dispatcher.providers["rf"] = prov
    await f.catalog.sync_upstream(prov.id, "rf", await prov.list_tools())
    ok = await f.dispatcher.dispatch("rf__echo", {"x": 1}, call_context())
    assert ok.status == "ok" and prov.calls == [("echo", {"x": 1})]
    pend = await f.dispatcher.dispatch("rf__send_message", {"to": "bob"}, call_context())
    assert pend.status == "pending_confirmation" and pend.draft_id
    assert len(prov.calls) == 1  # not executed
    bad = await f.dispatcher.dispatch("rf__nope_nope", {}, call_context())
    assert bad.status == "hallucinated" and bad.result.is_error


async def test_secret_resolver():
    sc = Scrubber()
    r = DictSecretResolver({"gh": "value-" + "1234567"}, bindings={"gh": {"u_gh"}},
                           scrubber=sc)
    assert await r.resolve("gh", upstream_id="u_gh", slot="/headers/Authorization")
    with pytest.raises(SecretNotAllowed):
        await r.resolve("gh", upstream_id="u_other", slot="/x")
    with pytest.raises(SecretNotFound):
        await r.resolve("missing", upstream_id="u_gh", slot="/x")
    r.locked = True
    with pytest.raises(VaultLocked):
        await r.resolve("gh", upstream_id="u_gh", slot="/x")
    assert "value-1234567" not in sc.scrub("leak value-1234567")


def test_secret_resolver_env_file(tmp_path):
    p = tmp_path / "dev.env"
    p.write_text("# comment\nA=1\nB = 'two'\n\nbad line\n", encoding="utf-8")
    r = DictSecretResolver.from_env_file(p)
    assert r.values == {"A": "1", "B": "two"}


async def test_calllog_usage_excludes_eval():
    f = FakeServices.build()
    now = datetime.now(UTC)

    def rec(tool, eval_id=None, age=0):
        return CallRecord(ts=now - timedelta(days=age), call_id="c", client_connection_id=None,
                          client_family="codex", client_mode="compact",
                          protocol_version="2026-07-28", tool=tool, upstream=None,
                          tier="catalog", via="call_tool", args_hash=b"h", args_size=0,
                          duration_ms=1, status="ok", eval_run_id=eval_id)

    for r in (rec("a"), rec("a", "run1"), rec("b", age=30)):
        await f.calllog.record(r)
    usage = await f.calllog.usage(now - timedelta(days=7))
    assert list(usage) == ["a"] and len(usage["a"]) == 1


async def test_outbox_approve_and_profile():
    f = FakeServices.build()
    entry = f.catalog.add_entry("rf", tool_def("send_message", effect="send"))
    d = await f.outbox.create_draft(entry, {"to": "bob"}, call_context())
    from selfmcp_core.contracts import Approval

    await f.outbox.approve(d.id, Approval("cli", "owner", datetime.now(UTC)))
    assert f.outbox.drafts[d.id].status == "approved"
    out = await f.dispatcher.draft_status(d.id, principal())
    assert out.result.structured == {"status": "approved"}
    assert len(await f.profile.summary(5)) == 5


async def test_provider_change_callback():
    prov = StaticToolProvider("rf", [])
    seen = []

    async def cb():
        seen.append(1)

    prov.on_tools_changed(cb)
    await prov.set_tools([tool_def("echo")])
    assert seen == [1]
