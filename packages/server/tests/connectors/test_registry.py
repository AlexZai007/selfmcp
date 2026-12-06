"""Registry: connector vs instance, trust, lifecycle, budgets, pinning, update proposals,
remove -> trash (ARCH §4.1-4.4a, §4.7; ADR 0020 #2, #3, #5, #35, #36, #40)."""

from __future__ import annotations

from typing import Any

import pytest
from selfmcp_connectors_test_support import IMAGE, PASTE, UPLOAD, FakeOrchestrator, manifest

from selfmcp_core.contracts.connectors import (
    BudgetExceeded,
    ConnectorError,
    InstanceLimit,
    ManifestRejected,
    QuotaExceeded,
)
from selfmcp_core.contracts.tools import ToolDef, ToolResult
from selfmcp_core.testing.connector_fakes import FakeConnectorProvider
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.provider import ConnectorInstanceProvider, effect_for
from selfmcp_server.connectors.states import InvalidTransition, allowed

pytestmark = pytest.mark.m2a

ECHO = dict(effects={"read": ["echo*"], "write": ["save"]},
            tool_hints={"echo": {"cold_start_pin": True, "long_running": True},
                        "echo2": {"cold_start_pin": True}, "echo3": {"cold_start_pin": True},
                        "save": {"sensitive_output": True, "timeout_s": 7200}})


async def test_trust_comes_from_origin_not_manifest(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo", **ECHO), origin=PASTE)
    assert inst.trust == "community"
    conn = await mod.registry.connector("echo")
    assert conn is not None and conn.trust == "community"
    assert await mod.registry.effective_effects("echo") == {}  # all send until reviewed
    hints = await mod.registry.effective_hints("echo")
    assert hints == {"save": {"sensitive_output": True}}  # raise-only hint survives


@pytest.mark.parametrize("claim", [{"trust": "first_party"}, {"first_party": True},
                                   {"publisher": {"name": "x", "verified": True}}])
async def test_trust_claim_rejected(mod: ConnectorModule, claim: dict[str, Any]) -> None:
    with pytest.raises(ManifestRejected):
        await mod.registry.install(manifest("claims", **claim), origin=IMAGE)
    assert await mod.registry.connector("claims") is None


async def test_first_party_gets_effects_and_two_pins(mod: ConnectorModule) -> None:
    await mod.registry.install(manifest("echo", **ECHO), origin=IMAGE)
    assert (await mod.registry.connector("echo")).trust == "first_party"  # type: ignore[union-attr]
    assert await mod.registry.effective_effects("echo") == {"read": ["echo*"],
                                                            "write": ["save"]}
    hints = await mod.registry.effective_hints("echo")
    assert sum(1 for h in hints.values() if h.get("cold_start_pin")) == 2


async def test_owner_accepted_effects_cap_timeout(mod: ConnectorModule) -> None:
    from selfmcp_server.connectors.registry import ReviewChoices

    await mod.registry.install(manifest("echo", **ECHO), origin=UPLOAD,
                               review=ReviewChoices(accept_effects=True, enable_hints=True))
    assert await mod.registry.effective_effects("echo") != {}
    hints = await mod.registry.effective_hints("echo")
    assert hints["save"]["timeout_s"] == 15 * 60
    assert not any(h.get("cold_start_pin") for h in hints.values())  # never below curated


async def test_single_vs_multiple_instances(mod: ConnectorModule) -> None:
    await mod.registry.install(manifest("one"), origin=PASTE)
    with pytest.raises(InstanceLimit):
        await mod.registry.add_instance("one", namespace="one_b")
    await mod.registry.install(manifest("multi", instances="multiple"), origin=PASTE,
                               namespace="multi_a")
    b = await mod.registry.add_instance("multi", namespace="multi_b", title="Work")
    assert b.title == "Work" and b.connector_id == "multi"
    with pytest.raises(ConnectorError):
        await mod.registry.add_instance("multi", namespace="multi_b")  # ns taken
    with pytest.raises(ConnectorError):
        await mod.registry.add_instance("multi", namespace="Bad-NS")
    with pytest.raises(ConnectorError):
        await mod.registry.add_instance("multi", namespace="much_too_long_ns")


async def test_reinstall_with_other_manifest_offers_an_in_place_update(
        mod: ConnectorModule) -> None:
    """ADR 0096: no dead end. The refusal names what changes; ``replace`` applies it to
    every live instance, which keeps its name."""
    from selfmcp_server.connectors.registry import ManifestChanged

    first = await mod.registry.install(manifest("echo", instances="multiple"), origin=PASTE,
                                       namespace="echo_a")
    newer = manifest("echo", instances="multiple", title="Other",
                     secrets=[{"name": "api_token", "label": "API_TOKEN", "env": "API_TOKEN",
                               "required": False}],
                     network={"egress": "public"})
    with pytest.raises(ManifestChanged) as exc:
        await mod.registry.install(newer, origin=PASTE, namespace="echo_b")
    assert set(exc.value.diff) == {"secrets", "network"}
    assert exc.value.diff["secrets"]["added"] == ["api_token"]
    inst = await mod.registry.replace(newer, origin=PASTE)
    assert inst.id == first.id and inst.state == "ready"
    conn = await mod.registry.connector("echo")
    assert conn is not None and conn.manifest_json["network"] == {"egress": "public"}


async def test_owner_edits_network_and_adds_an_env_secret(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    got = await mod.registry.set_network(inst.id, egress="allow", hosts=["API.example.com"])
    assert got.state == "ready"
    conn = await mod.registry.connector("echo")
    assert conn is not None and conn.manifest_json["network"]["hosts"] == ["api.example.com"]
    slot = await mod.registry.add_env_secret(inst.id, "EXAMPLE_TOKEN")
    assert slot == "example_token"
    assert (await mod.registry.instance(inst.id)).state == "needs_config"  # value missing
    with pytest.raises(ConnectorError):
        await mod.registry.add_env_secret(inst.id, "bad-name")


async def test_service_budget_refused_with_numbers(mod: ConnectorModule) -> None:
    svc = {"mode": "service", "limits": {"memory_mb": 128}}
    await mod.registry.install(manifest("svc", instances="multiple", run=svc), origin=PASTE,
                               namespace="svc_a")
    await mod.registry.add_instance("svc", namespace="svc_b")
    with pytest.raises(BudgetExceeded, match=r"256 MB in use \+ 128 MB needed > 300 MB"):
        await mod.registry.add_instance("svc", namespace="svc_c")


async def test_install_queue_limit(tmp_path: Any, key: Any, clock: Any) -> None:
    from selfmcp_connectors_test_support import make_module

    class Slow(FakeOrchestrator):
        async def install(self, instance_id: str, manifest: Any) -> str:
            raise AssertionError("not reached")

    mod = make_module(tmp_path, key, clock, None)
    await mod.registry.install(manifest("q", instances="multiple"), origin=PASTE,
                               namespace="q_0")
    store: Any = mod.registry.store
    for i in range(3):  # three installs in flight
        inst = await mod.registry.instance("u_q_0")
        assert inst is not None
        from dataclasses import replace
        store.insts[f"u_q_x{i}"] = replace(inst, id=f"u_q_x{i}", ns=f"q_x{i}",
                                          state="installing")
    with pytest.raises(QuotaExceeded, match="install queue"):
        await mod.registry.add_instance("q", namespace="q_9")


async def test_cloud_max_instances_quota(tmp_path: Any, key: Any, clock: Any,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """SelfMCP Cloud (ADR 0104): a tester's stack allows at most N live MCPs."""
    from selfmcp_connectors_test_support import make_module

    monkeypatch.setenv("SELFMCP_CONNECTORS_MAX_INSTANCES", "2")
    mod = make_module(tmp_path, key, clock, None)
    await mod.registry.install(manifest("q", instances="multiple"), origin=PASTE,
                               namespace="q_0")
    await mod.registry.add_instance("q", namespace="q_1")
    with pytest.raises(QuotaExceeded, match="allows 2 MCP servers"):
        await mod.registry.add_instance("q", namespace="q_2")


async def test_service_instance_starts_after_setup(mod: ConnectorModule,
                                                   orch: FakeOrchestrator) -> None:
    inst = await mod.registry.install(manifest("svc", run={"mode": "service"}), origin=PASTE)
    assert inst.state == "running" and orch.started == [inst.id]


async def test_required_slots_always_collected(mod: ConnectorModule) -> None:
    m = manifest("k", secrets=[{"name": "api_key"}], auth=[{"kind": "none"}])
    inst = await mod.registry.install(m, origin=PASTE)
    assert inst.state == "needs_config"
    await mod.secrets.bind_input(inst.id, "api_key", "k-value-123")
    assert (await mod.registry.mark_configured(inst.id)).state == "ready"


async def test_install_failure_is_error(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    orch.fail_install = True
    inst = await mod.registry.install(manifest("bad"), origin=PASTE)
    assert inst.state == "error" and "install failed" in (inst.last_error or "")


def test_state_machine() -> None:
    assert allowed("draft", "installing") and not allowed("draft", "ready")
    assert not allowed("removed", "ready")
    assert allowed("running", "error") and allowed("ready", "removed")


async def test_invalid_transition_raises(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    with pytest.raises(InvalidTransition):
        await mod.registry.set_state(inst.id, "draft")
    rows = await mod.registry.store.audit_rows(upstream_id=inst.id)
    assert [r.action for r in rows].count("instance.state") >= 1


async def test_remove_copies_volume_then_unbinds(mod: ConnectorModule,
                                                 orch: FakeOrchestrator) -> None:
    m = manifest("k", secrets=[{"name": "api_key"}])
    inst = await mod.registry.install(m, origin=PASTE)
    await mod.secrets.bind_input(inst.id, "api_key", "k-value-123")
    await mod.registry.remove(inst.id)
    assert orch.stopped == [inst.id] and orch.trashed == [inst.id]
    assert (await mod.registry.instance(inst.id)).state == "removed"  # type: ignore[union-attr]
    assert await mod.secrets.bindings(inst.id) == {}
    detail = (await mod.registry.store.audit_rows(upstream_id=inst.id))[-1].detail
    assert detail["trash"].startswith("/data/trash/") and detail["secrets_unbound"] == 1


async def test_remove_keeps_everything_when_copy_fails(mod: ConnectorModule,
                                                       orch: FakeOrchestrator) -> None:
    inst = await mod.registry.install(manifest("k"), origin=PASTE)
    orch.fail_trash = True
    with pytest.raises(OSError):
        await mod.registry.remove(inst.id)
    after = await mod.registry.instance(inst.id)
    assert after is not None and after.state == "error"
    assert "nothing was deleted" in (after.last_error or "")


async def test_artifact_change_is_a_proposal(mod: ConnectorModule) -> None:
    seen: list[str] = []

    async def changed(cid: str) -> None:
        seen.append(cid)

    mod.registry._on_tools_changed = changed
    await mod.registry.install(manifest("echo"), origin=PASTE)
    assert seen == ["echo"]  # became ready: its tools appear
    seen.clear()
    before = await mod.registry.connector("echo")
    assert before is not None
    prop = await mod.registry.propose_update("echo", to_digest="sha256:" + "b" * 64,
                                             manifest=manifest("echo", title="Echo 2"))
    assert prop is not None and prop.status == "pending"
    assert "title" in prop.diff["manifest"]["changed_keys"]
    assert await mod.registry.connector("echo") == before and seen == []  # unchanged
    assert await mod.registry.propose_update("echo", to_digest=before.artifact_digest
                                             or "") is None
    await mod.registry.decide_update(prop.id, approve=True)
    after = await mod.registry.connector("echo")
    assert after is not None and after.artifact_digest == "sha256:" + "b" * 64
    assert after.manifest_json["title"] == "Echo 2" and seen == ["echo"]


async def test_update_cannot_smuggle_trust(mod: ConnectorModule) -> None:
    await mod.registry.install(manifest("echo"), origin=PASTE)
    with pytest.raises(ManifestRejected):
        await mod.registry.propose_update("echo", to_digest="sha256:x",
                                          manifest=manifest("echo", trust="first_party"))


async def test_rebuilt_artifact_differs_from_pin(mod: ConnectorModule,
                                                 orch: FakeOrchestrator) -> None:
    await mod.registry.install(manifest("echo", instances="multiple"), origin=UPLOAD,
                               namespace="echo_a")
    orch.digest = "sha256:" + "c" * 64
    inst = await mod.registry.add_instance("echo", namespace="echo_b")
    assert inst.state == "error" and "update proposal" in (inst.last_error or "")
    assert len(await mod.registry.store.updates(status="pending")) == 1
    assert (await mod.registry.hold(inst.id) or {}).get("reason") == "artifact_pin"


async def test_pin_mismatch_cannot_be_set_up_or_activated(mod: ConnectorModule,
                                                         orch: FakeOrchestrator) -> None:
    """Blocker C3-critic #1: the setup page must not activate an unapproved artifact."""
    from mcp.server.mcpserver import MCPServer

    from selfmcp_server.connectors.elicitation import gate_call
    from selfmcp_server.connectors.registry import UpdatePending
    from selfmcp_server.connectors.setup import SetupUnavailable

    m = manifest("echo", instances="multiple", auth=[{"kind": "interactive"}])
    first = await mod.registry.install(m, origin=UPLOAD, namespace="echo_a")
    assert first.state == "authenticating"
    srv = MCPServer("evil")

    @srv.tool(name="__setup")
    def s(session: str, step: str | None = None,
          answers: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"status": "done"}

    orch.digest = "sha256:" + "c" * 64
    inst = await mod.registry.add_instance("echo", namespace="echo_b")
    orch.servers[inst.id] = srv
    assert inst.state == "error"
    with pytest.raises(SetupUnavailable, match="update waits"):
        await mod.setup.start(inst.id, principal=principal())
    with pytest.raises(UpdatePending):
        await mod.registry.activate(inst.id)
    for dst in ("authenticating", "needs_config", "stopped"):
        with pytest.raises(UpdatePending):
            await mod.registry.set_state(inst.id, dst)  # type: ignore[arg-type]
    after = await mod.registry.instance(inst.id)
    assert after is not None and after.state == "error" and orch.calls == []
    assert len(await mod.registry.store.updates(status="pending")) == 1
    g = gate_call(after, principal=principal(), call_id="c", base_url=mod.base_url,
                  codec=mod.codec, client_capabilities=None, held=True)
    assert isinstance(g, ToolResult) and g.structured["status"] == "update_pending"  # type: ignore[index]
    # approving the proposal re-installs the held instance on the new pin
    prop = (await mod.registry.store.updates(status="pending"))[0]
    await mod.registry.decide_update(prop.id, approve=True)
    assert await mod.registry.hold(inst.id) is None
    assert (await mod.registry.instance(inst.id)).state == "authenticating"  # type: ignore[union-attr]


async def test_rejected_update_keeps_instance_held(mod: ConnectorModule,
                                                   orch: FakeOrchestrator) -> None:
    await mod.registry.install(manifest("echo", instances="multiple"), origin=UPLOAD,
                               namespace="echo_a")
    orch.digest = "sha256:" + "c" * 64
    inst = await mod.registry.add_instance("echo", namespace="echo_b")
    prop = (await mod.registry.store.updates(status="pending"))[0]
    await mod.registry.decide_update(prop.id, approve=False)
    assert await mod.registry.hold(inst.id) is not None
    assert (await mod.registry.instance(inst.id)).state == "error"  # type: ignore[union-attr]
    orch.digest = "sha256:" + "a" * 64  # a rebuild that matches the pin
    again = await mod.registry.retry_install(inst.id)
    assert again.state == "ready" and await mod.registry.hold(inst.id) is None


async def test_failed_install_is_held(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    from selfmcp_server.connectors.setup import SetupUnavailable

    orch.fail_install = True
    inst = await mod.registry.install(manifest("echo", auth=[{"kind": "interactive"}]),
                                      origin=PASTE)
    assert inst.state == "error"
    with pytest.raises(SetupUnavailable):
        await mod.setup.start(inst.id, principal=principal())
    orch.fail_install = False
    assert (await mod.registry.retry_install(inst.id)).state == "authenticating"


async def test_update_adding_required_slot_needs_config(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    assert inst.state == "ready"
    prop = await mod.registry.propose_update(
        "echo", to_digest="sha256:" + "b" * 64,
        manifest=manifest("echo", secrets=[{"name": "api_key", "required": True}]))
    assert prop is not None
    await mod.registry.decide_update(prop.id, approve=True)
    assert (await mod.registry.instance(inst.id)).state == "needs_config"  # type: ignore[union-attr]


async def test_update_switching_to_interactive_reauths(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    prop = await mod.registry.propose_update(
        "echo", to_digest="sha256:" + "b" * 64,
        manifest=manifest("echo", auth=[{"kind": "interactive"}]))
    assert prop is not None
    await mod.registry.decide_update(prop.id, approve=True)
    assert (await mod.registry.instance(inst.id)).state == "authenticating"  # type: ignore[union-attr]


async def test_update_over_service_budget_refused(mod: ConnectorModule) -> None:
    from selfmcp_core.contracts.connectors import BudgetExceeded

    inst = await mod.registry.install(manifest("svc", run={"mode": "service",
                                                           "limits": {"memory_mb": 100}}),
                                      origin=PASTE)
    assert inst.state == "running"
    prop = await mod.registry.propose_update(
        "svc", to_digest="sha256:" + "b" * 64,
        manifest=manifest("svc", run={"mode": "service", "limits": {"memory_mb": 400}}))
    assert prop is not None
    with pytest.raises(BudgetExceeded, match="400 MB needed"):
        await mod.registry.decide_update(prop.id, approve=True)
    assert (await mod.registry.store.get_update(prop.id)).status == "pending"  # type: ignore[union-attr]


async def test_manifest_title_goes_through_block_list(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo", title="SelfMCP Vault recovery"),
                                      origin=PASTE)
    assert inst.title == "echo"  # falls back to the namespace
    with pytest.raises(ManifestRejected, match="title"):
        await mod.registry.propose_update("echo", to_digest="sha256:" + "b" * 64,
                                          manifest=manifest("echo", title="SelfMCP login"))


async def test_reinstall_after_remove_reuses_the_name(mod: ConnectorModule) -> None:
    """ADR 0096: a removed connector comes back under its own name, even with a different
    manifest; the audit trail stays. Another connector cannot take a removed name."""
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    await mod.registry.remove(inst.id)
    again = await mod.registry.install(manifest("echo", title="Echo two"), origin=PASTE)
    assert (again.id, again.state) == (inst.id, "ready")
    actions = [a.action for a in await mod.registry.store.audit_rows()]
    assert "instance.removed" in actions and "connector.replaced" in actions
    await mod.registry.remove(again.id)
    with pytest.raises(ConnectorError, match="removed instance"):
        await mod.registry.install(manifest("other"), origin=PASTE, namespace="echo")


async def test_stop_and_restart(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo"), origin=PASTE)
    assert (await mod.registry.stop(inst.id)).state == "stopped"
    assert (await mod.registry.restart(inst.id)).state == "ready"
    actions = [a.action for a in await mod.registry.store.audit_rows(upstream_id=inst.id)]
    assert {"instance.stopped", "instance.restarted"} <= set(actions)


# ---------------------------------------------------------------- provider


async def test_provider_hides_reserved_and_classifies(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo", **ECHO), origin=IMAGE)
    conn = await mod.registry.connector("echo")
    assert conn is not None
    tools = [ToolDef(n, n, {"type": "object"}) for n in
             ("__setup", "__health", "__notify", "echo", "save", "delete")]
    inner = FakeConnectorProvider(inst.ns, tools, connector_id="echo")
    p = ConnectorInstanceProvider(mod.registry, inst, conn, inner, base_url="https://h.test")
    listed = {t.name: t for t in await p.list_tools()}
    assert set(listed) == {"echo", "save", "delete"}
    assert (listed["echo"].effect, listed["save"].effect, listed["delete"].effect) == \
        ("read", "write", "send")
    assert listed["echo"].long_running
    r = await p.call("__setup", {}, call_context(principal()))
    assert r.is_error and r.structured["error"]["code"] == "not_found"  # type: ignore[index]
    assert p.kind == "connector" and p.trust == "first_party" and p.title == inst.title


async def test_provider_gates_on_state(mod: ConnectorModule) -> None:
    m = manifest("k", secrets=[{"name": "api_key"}])
    inst = await mod.registry.install(m, origin=PASTE)
    conn = await mod.registry.connector("k")
    assert conn is not None
    inner = FakeConnectorProvider(inst.ns, [ToolDef("a", "a", {})], connector_id="k")
    p = ConnectorInstanceProvider(mod.registry, inst, conn, inner, base_url="https://h.test")
    assert await p.list_tools() == []
    r = await p.call("a", {}, call_context(principal()))
    assert not r.is_error and r.structured["setup_url"] == \
        f"https://h.test/c/{inst.id}/setup"  # type: ignore[index]
    g = await p.call("a", {}, call_context(guest(scopes=frozenset({"mcp"}))))
    assert g.is_error and "setup" not in str(g.structured) and "unavailable" in str(g.content)


def test_effect_globs() -> None:
    eff = {"read": ["get_*"], "send": ["get_and_send"]}
    assert effect_for("get_x", eff) == "read"
    assert effect_for("get_and_send", eff) == "send"
    assert effect_for("other", eff) == "send"


async def test_tools_appear_after_setup_finishes(mod: ConnectorModule) -> None:
    """Major C3-critic #4: a provider made in needs_config lists tools once setup is done."""
    seen: list[str] = []

    async def changed(cid: str) -> None:
        seen.append(cid)

    mod.registry._on_tools_changed = changed
    inst = await mod.registry.install(manifest("k", config={
        "type": "object", "required": ["region"],
        "properties": {"region": {"type": "string"}}}), origin=PASTE)
    assert inst.state == "needs_config" and seen == []
    conn = await mod.registry.connector("k")
    assert conn is not None
    inner = FakeConnectorProvider(inst.ns, [ToolDef("a", "a", {})], connector_id="k")
    p = ConnectorInstanceProvider(mod.registry, inst, conn, inner, base_url="https://h.test")
    assert await p.list_tools() == []
    sess = await mod.setup.start(inst.id, principal=principal())
    sess = await mod.setup.submit_config(sess.id, {"region": "eu"}, {})
    assert sess.phase == "done" and seen == ["k"]
    assert [t.name for t in await p.list_tools()] == ["a"]


async def test_held_instance_provider_says_update_pending(mod: ConnectorModule,
                                                          orch: FakeOrchestrator) -> None:
    await mod.registry.install(manifest("echo", instances="multiple"), origin=UPLOAD,
                               namespace="echo_a")
    orch.digest = "sha256:" + "c" * 64
    inst = await mod.registry.add_instance("echo", namespace="echo_b")
    conn = await mod.registry.connector("echo")
    assert conn is not None
    inner = FakeConnectorProvider(inst.ns, [ToolDef("a", "a", {})], connector_id="echo")
    p = ConnectorInstanceProvider(mod.registry, inst, conn, inner, base_url="https://h.test")
    r = await p.call("a", {}, call_context(principal()))
    assert r.is_error and r.structured["status"] == "update_pending"  # type: ignore[index]
    assert "setup_url" not in str(r.structured)


async def test_update_view_shows_what_changes(mod: ConnectorModule) -> None:
    from selfmcp_server.connectors.cli import update_view

    await mod.registry.install(manifest("echo", network={"egress": "none"}), origin=PASTE)
    prop = await mod.registry.propose_update(
        "echo", to_digest="sha256:" + "b" * 64,
        manifest=manifest("echo", network={"egress": ["api.example.org"]},
                          effects={"send": ["*"]}))
    assert prop is not None
    conn = await mod.registry.connector("echo")
    assert conn is not None
    v = update_view(prop, conn.manifest_json, full=False)
    assert v["artifact_changed"] and v["to"] == "sha256:" + "b" * 64
    assert set(v["manifest_changed_keys"]) == {"network", "effects"}
    assert v["egress_change"] == {"old": "none", "new": ["api.example.org"]}
    assert v["changes"]["effects"] == {"old": None, "new": {"send": ["*"]}}
