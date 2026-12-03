"""Connector contracts and fakes (fix F11, ADR 0020 #5/#19/#22/#23/#40)."""

import dataclasses
import uuid
from datetime import UTC, datetime

import pytest

import selfmcp_core.contracts as c
from selfmcp_core.contracts.connectors import ConnectorEvent, event_types, output_slots
from selfmcp_core.testing import fakes


def test_reserved_names():
    assert all(c.is_reserved_tool(n) for n in c.RESERVED_TOOLS)
    assert c.is_reserved_tool("__anything") and not c.is_reserved_tool("search")


def test_trust_order_and_no_trust_on_manifest_surface():
    assert c.TRUST_ORDER[0] == "first_party" and c.TRUST_ORDER[-1] == "ai"
    m = fakes.fake_manifest("echo")
    assert not hasattr(m, "trust") and "trust" not in m.to_json()


def test_event_has_no_principal():
    names = {f.name for f in dataclasses.fields(ConnectorEvent)}
    assert not names & {"principal", "principal_id", "author"}
    ev = ConnectorEvent("ev_1", "u_mail_a", "mail.received", datetime.now(UTC), {"x": 1})
    assert ev.source == "connector:u_mail_a"


# ---------------------------------------------------------------- setup results

def test_parse_need_input_password_step_is_sensitive():
    r = c.parse_setup_result({"status": "need_input", "step": {
        "id": "password", "title": "Password", "message": "Cloud password.",
        "schema": {"type": "object", "properties": {"password": {"type": "string",
                                                                 "format": "password"}}}},
        "retry_after_s": None})
    assert r.status == "need_input" and r.step.is_sensitive


def test_parse_done_hides_outputs_from_repr():
    r = c.parse_setup_result({"status": "done", "account_label": "@a",
                              "secret_outputs": {"session": "planted-secret-value"}})
    assert r.secret_outputs["session"] == "planted-secret-value"
    assert "planted-secret-value" not in repr(r)


@pytest.mark.parametrize("raw", [
    None, [], {"status": "maybe"},
    {"status": "need_input"},
    {"status": "need_input", "step": {"id": "Bad Id", "title": "t",
                                      "schema": {"type": "object", "properties": {}}}},
    {"status": "need_input", "step": {"id": "a", "title": "t", "schema": {"type": "string"}}},
    {"status": "need_input", "step": {"id": "a", "title": "x" * 201,
                                      "schema": {"type": "object", "properties": {}}}},
    {"status": "need_input", "retry_after_s": True, "step": {
        "id": "a", "title": "t", "schema": {"type": "object", "properties": {}}}},
    {"status": "done", "secret_outputs": {"session": 1}},
    {"status": "done", "secret_outputs": {"__setup": "x"}},
    {"status": "error", "message": "", "restart": True},
    {"status": "error", "message": "m", "restart": "yes"},
])
def test_parse_rejects_malformed(raw):
    with pytest.raises(ValueError):
        c.parse_setup_result(raw)


# ---------------------------------------------------------------- registry

async def test_registry_single_vs_multiple_instances():
    reg = fakes.FakeConnectorRegistry()
    tg = fakes.fake_manifest("chat", run="service", secrets=["api_hash"], outputs=["session"])
    inst = await reg.install(tg, origin=c.SourceOrigin("image", digest="sha256:x"))
    assert inst.trust == "first_party" and inst.state == "needs_config"
    with pytest.raises(c.InstanceLimit):
        await reg.add_instance("chat", namespace="chat2")
    mail = fakes.fake_manifest("mail", instances="multiple")
    a = await reg.install(mail, origin=c.SourceOrigin("paste"), namespace="mail_a")
    b = await reg.add_instance("mail", namespace="mail_b")
    assert a.trust == b.trust == "community" and a.id != b.id
    assert len(await reg.instances(connector_id="mail")) == 2


# ---------------------------------------------------------------- secret outputs

async def test_secret_sink_only_declared_slots_and_fresh_items():
    reg = fakes.FakeConnectorRegistry()
    m = fakes.fake_manifest("chat", outputs=["session"])
    inst = await reg.install(m, origin=c.SourceOrigin("image"))
    sink = fakes.DictSecretSink(reg)
    sink.owner_items["owner/github"] = "owner-value"
    ref = await sink.write_output(inst.id, "session", "s1")
    assert ref == await sink.write_output(inst.id, "session", "s2")  # same core item
    assert sink.items[ref] == "s2" and sink.owner_items["owner/github"] == "owner-value"
    with pytest.raises(c.SecretNotAllowed):
        await sink.write_output(inst.id, "api_hash", "x")
    with pytest.raises(c.SecretNotAllowed):
        await sink.write_output("u_other", "session", "x")
    assert output_slots(m) == {"session"}


# ---------------------------------------------------------------- events + rules

async def test_events_validate_types_and_cap_rows():
    reg = fakes.FakeConnectorRegistry()
    m = fakes.fake_manifest("burst", run="service", events=[("tick", False), ("msg", True)])
    inst = await reg.install(m, origin=c.SourceOrigin("upload"))
    caps = c.EventCaps(max_rows=10, degrade_cap_hits_per_hour=3)
    ev = fakes.FakeConnectorEvents(reg, caps=caps)
    rep = await ev.ingest(inst.id, [{"type": "tick", "data": {"i": i}} for i in range(12)]
                          + [{"type": "undeclared", "data": {}},
                             {"type": "tick", "data": {"x": "y" * 20_000}}])
    assert rep.accepted == 12 and rep.dropped_oldest == 2
    assert rep.rejected == {"undeclared_type": 1, "too_large": 1}
    assert ev.rows(inst.id) == 10 and not rep.degraded  # two cap hits so far
    rep = await ev.ingest(inst.id, [{"type": "msg", "data": {}}])  # third hit
    assert rep.degraded and ev.rows(inst.id) == 10
    rep = await ev.ingest(inst.id, [{"type": "tick", "data": {}}])
    assert rep.accepted == 0 and rep.rejected == {"degraded": 1}
    assert (await ev.recent(upstream_id=inst.id, type="msg"))[0].sensitive
    assert event_types(m) == {"tick", "msg"}


def test_notification_rule_is_bound_to_instance_and_type():
    rule = c.NotificationRule(uuid.uuid4(), "u_mail_a", "mail.received")
    now = datetime.now(UTC)
    assert rule.matches(ConnectorEvent("1", "u_mail_a", "mail.received", now, {}))
    assert not rule.matches(ConnectorEvent("2", "u_mail_b", "mail.received", now, {}))
    assert not rule.matches(ConnectorEvent("3", "u_mail_a", "mail.sent", now, {}))
    off = dataclasses.replace(rule, enabled=False)
    assert not off.matches(ConnectorEvent("4", "u_mail_a", "mail.received", now, {}))


def test_connector_provider_is_a_tool_provider():
    p = fakes.FakeConnectorProvider("mail_a", [fakes.tool_def("search")], connector_id="mail")
    assert isinstance(p, c.ToolProvider) and isinstance(p, c.ConnectorToolProvider)
    assert p.kind == "connector" and p.source_kind == "local"


def test_fake_services_bundle_has_m2a_parts():
    s = fakes.FakeServices.build()
    assert s.connector_events.registry is s.connectors is s.secret_sink.registry
    assert isinstance(s.devices, fakes.FakeDeviceRegistry)


async def test_connect_service_contract_and_fake():
    from selfmcp_core.contracts import ColdStartHint, ConnectOutcome
    from selfmcp_core.testing.connector_fakes import FakeConnectService
    from selfmcp_core.testing.fakes import principal

    out = ConnectOutcome("refused", "Too many drafts this hour.")
    assert out.link is None and out.service is None
    svc = FakeConnectService(out, hints=[ColdStartHint("u_a", "find", "curated")])
    got = await svc.connect("https://mcp.example.com/mcp", principal=principal(),
                            reason=None, channel="model")
    assert got is out and svc.calls[0][1:] == ("owner", "model")
    assert [h.tool for h in await svc.cold_start_hints()] == ["find"]
