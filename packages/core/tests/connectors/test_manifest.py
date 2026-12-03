"""Manifest parsing (ARCH §4.2, ADR 0020 #2/#5/#40)."""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from selfmcp_core.connectors import Manifest, ManifestInvalid, manifest_hash, parse_manifest
from selfmcp_core.contracts.connectors import ConnectorManifest, event_types, output_slots

pytestmark = [pytest.mark.m2a, pytest.mark.connectors]


def base(**over: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "schema": "selfmcp.connector/v1", "id": "echo", "title": "Echo",
        "description": "Echoes text.", "version": "1.0.0",
        "source": {"kind": "local", "path": "connectors/echo", "lock": "uv.lock"},
    }
    d.update(over)
    return d


def rejects(d: dict[str, Any], fragment: str) -> ManifestInvalid:
    with pytest.raises(ManifestInvalid) as e:
        parse_manifest(d)
    assert fragment in str(e.value), str(e.value)
    return e.value


def test_full_manifest_parses_and_satisfies_contract(manifest_text):
    m = parse_manifest(manifest_text("full-service.yaml"))
    contract: ConnectorManifest = m  # structural check (mypy)
    assert contract.instances == "single" and m.run.mode == "service"
    assert output_slots(m) == {"session"}
    assert event_types(m) == {"message.received"}
    assert m.effects.of("search") == "read" and m.effects.of("send") == "send"
    assert m.effects.of("unlisted_tool") == "send"
    assert m.select_auth({"provider": "hosted"}).kind == "oauth"
    assert m.select_auth({"provider": "self"}).kind == "interactive"
    assert m.config_defaults() == {"cache_chats": [], "provider": "hosted"}


def test_defaults_are_safe():
    m = parse_manifest(base())
    assert m.instances == "single" and m.run.mode == "on_demand"
    assert m.network.egress == "none" and m.placement == "server"
    assert [a.kind for a in m.auth] == ["none"]
    assert m.effects.of("anything") == "send"


def test_yaml_and_mapping_give_same_hash():
    d = base()
    assert manifest_hash(parse_manifest(d)) == manifest_hash(parse_manifest(yaml.safe_dump(d)))
    d2 = base(version="1.0.1")
    assert parse_manifest(d).hash != parse_manifest(d2).hash


def test_to_json_roundtrip(manifest_text):
    m = parse_manifest(manifest_text("full-service.yaml"))
    again = parse_manifest(m.to_json())
    assert again == m and again.hash == m.hash


@pytest.mark.parametrize("key", ["trust", "first_party", "Official", "verified", "badge"])
def test_trust_key_at_top_level_rejected(key):
    e = rejects(base(**{key: True}), "may not declare trust")
    assert e.code == "trust_claim" and e.trust_claim


def test_trust_key_nested_rejected():
    d = base(publisher={"name": "x", "verified": True})
    assert rejects(d, "publisher.verified").code == "trust_claim"
    d = base()
    d["source"] = {**d["source"], "trust": "first_party"}
    assert rejects(d, "source.trust").code == "trust_claim"


def test_claims_first_party_fixture_rejected_at_parse(manifest_text):
    with pytest.raises(ManifestInvalid) as e:
        parse_manifest(manifest_text("claims-first-party.yaml"))
    assert e.value.code == "trust_claim"


def test_unknown_keys_rejected():
    rejects(base(extension={"x": 1}), "extension")
    d = base()
    d["run"] = {"mode": "on_demand", "privileged": True}
    rejects(d, "privileged")


def test_wrong_schema_and_bad_yaml():
    rejects(base(schema="selfmcp.connector/v2"), "schema must be")
    with pytest.raises(ManifestInvalid):
        parse_manifest("a: [unclosed")
    with pytest.raises(ManifestInvalid):
        parse_manifest("- a list")


@pytest.mark.parametrize("cid", ["Echo", "__setup", "1abc", "a" * 41, "with space"])
def test_bad_ids(cid):
    rejects(base(id=cid), "id")


HIDDEN = ["\u202e", "\u200b", "\u00ad", "\u2061", "\ufe0f", "\u180e", "\U000e0041"]


@pytest.mark.parametrize("ch", HIDDEN)
@pytest.mark.parametrize("where", ["tags", "publisher", "secret_label", "secret_desc",
                                   "account_kind", "effects", "hint_key"])
def test_hidden_characters_everywhere_a_reviewer_reads(ch, where):
    text = f"Self{ch}MCP"
    over: dict[str, Any] = {
        "tags": {"tool_hints": {"echo": {"tags_en": [text]}}},
        "publisher": {"publisher": {"name": text}},
        "secret_label": {"secrets": [{"name": "k", "label": text, "env": "K"}]},
        "secret_desc": {"secrets": [{"name": "k", "label": "K", "env": "K",
                                     "description": text}]},
        "account_kind": {"account_kind": text},
        "effects": {"effects": {"read": [f"ec{ch}ho"]}},
        "hint_key": {"tool_hints": {f"ec{ch}ho": {}}},
    }[where]
    rejects(base(**over), "hidden characters")


def test_hidden_characters_in_model_visible_text():
    rejects(base(description="Read mail‮evil"), "hidden characters")
    rejects(base(title="Ec​ho"), "hidden characters")


@pytest.mark.parametrize("hosts,frag", [
    (["10.0.0.0/8"], "not a public network"),
    (["169.254.169.254/32"], "not a public network"),
    (["100.64.0.0/10"], "not a public network"),
    (["fd00::/8"], "not a public network"),
    (["127.0.0.1"], "not a public network"),
    (["0.0.0.0/0"], "whole address space"),
    (["Not_A_Host"], "neither"),
    (["{config.host}.evil.example.com"], "exactly {config.x}"),
    (["{secret.token}"], "exactly {config.x}"),
])
def test_network_rules(hosts, frag):
    rejects(base(network={"egress": "allow", "hosts": hosts},
                 config={"type": "object", "properties": {"host": {"type": "string"}}}), frag)


def test_network_needs_allow_for_hosts():
    rejects(base(network={"egress": "public", "hosts": ["api.example.com"]}), "only with egress")
    rejects(base(network={"egress": "allow"}), "needs hosts")


def test_network_config_template_needs_property():
    rejects(base(network={"egress": "allow", "hosts": ["{config.imap}"]}), "no config property")
    ok = base(network={"egress": "allow", "hosts": ["{config.server}"]},
              config={"type": "object", "properties": {"server": {"type": "string"}}})
    assert parse_manifest(ok).network.hosts == ["{config.server}"]


def test_templates_reference_declared_names():
    rejects(base(entrypoint={"args": ["{secret.nope}"]}), "no secret slot")
    rejects(base(entrypoint={"args": ["{env.HOME}"]}), "only config/secret")


def test_config_subset():
    def cfg(props: dict[str, Any]) -> dict[str, Any]:
        return base(config={"type": "object", "properties": props})
    rejects(cfg({"pw": {"type": "string", "format": "password"}}), "secrets go in")
    rejects(cfg({"o": {"type": "object"}}), "type must be")
    rejects(cfg({"a": {"type": "array", "items": {"type": "integer"}}}), "arrays must be")
    rejects(cfg({"a": {"type": "string", "$ref": "#/x"}}), "unsupported keys")
    rejects(cfg({"u": {"type": "string", "x-help-url": "https://evil.example.net/x"}}),
            "not in help_hosts")
    d = cfg({"u": {"type": "string", "x-help-url": "https://help.example.com/x"}})
    d["help_hosts"] = ["help.example.com"]
    parse_manifest(d)
    d = base(config={"type": "object", "properties": {}, "required": ["missing"]})
    rejects(d, "required must list")


def test_reserved_names():
    rejects(base(tool_hints={"__setup": {"cold_start_pin": True}}), "reserved")
    rejects(base(effects={"read": ["__*"]}), "reserved")
    rejects(base(secrets=[{"name": "__x", "label": "x", "env": "X"}]), "bad secret slot")
    d = base(run={"mode": "service"}, events=[{"type": "__emit"}])
    rejects(d, "bad event type")


def test_events_only_for_service():
    rejects(base(events=[{"type": "item.created"}]), "only service connectors")
    m = parse_manifest(base(run={"mode": "service"}, events=[{"type": "item.created"}]))
    assert m.events[0].schema_ == {"type": "object"}


def test_remote_rules(manifest_text):
    remote = {"kind": "remote", "url": "https://mcp.example.com/mcp"}
    rejects(base(source=remote), "streamable-http")
    rejects(base(source={"kind": "remote", "url": "http://mcp.example.com/mcp"},
                 transport="streamable-http"), "https")
    for url in ("https://u:pw@mcp.example.com/", "https://ghp_tok0123456789@mcp.example.com/",
                "https://user@mcp.example.com/", "https://{config.u}@mcp.example.com/"):
        rejects(base(source={"kind": "remote", "url": url}, transport="streamable-http"),
                "credentials")
    rejects(base(source={"kind": "remote", "url": "https://mcp.example.com/mcp#t=x"},
                 transport="streamable-http"), "fragment")
    ok = base(source={"kind": "remote", "url": "https://{secret.url_userinfo}@h.example.com/"},
              transport="streamable-http",
              secrets=[{"name": "url_userinfo", "label": "U", "inject": "arg"}])
    assert parse_manifest(ok).source.url.startswith("https://{secret.url_userinfo}@")
    # shorthand IPv4 loopback forms are refused offline too
    for host in ("127.1", "0177.0.0.1", "0x7f.1", "2130706433", "0x7f000001"):
        rejects(base(source={"kind": "remote", "url": f"https://{host}/mcp"},
                     transport="streamable-http"), "private")
    rejects(base(transport="sse"), "sse is accepted for remote")
    rejects(base(source=remote, transport="streamable-http", run={"mode": "service"}),
            "remote sources have no")
    parse_manifest(manifest_text("remote-minimal.yaml"))


def test_source_pins():
    rejects(base(source={"kind": "git", "url": "https://git.example.com/a/b", "commit": "main"}),
            "full commit SHA")
    rejects(base(source={"kind": "oci", "image": "ghcr.io/x/y", "digest": "sha256:abc"}),
            "sha256")
    rejects(base(source={"kind": "local", "path": "../etc"}), "bad path")
    rejects(base(source={"kind": "npm", "identifier": "Bad Name"}), "npm package name")


def test_secret_slot_shapes():
    rejects(base(secrets=[{"name": "k", "label": "K", "inject": "env"}]), "valid env name")
    rejects(base(secrets=[{"name": "k", "label": "K", "inject": "header"}]), "header name")
    rejects(base(secrets=[{"name": "k", "label": "K", "env": "A"},
                          {"name": "k", "label": "K", "env": "B"}]), "duplicate")


def test_volume_paths():
    # the orchestrator's allow-list: /var/lib/<x> or /data/<x> only
    for path in ("/run/bridge", "/", "relative", "/a/../b", "/tmp", "/app", "/run/bridge/x",
                 "/run/secrets/x", "/proc/x", "/data", "/var/lib", "/data/../etc",
                 "/data//x", "/data/a b"):
        rejects(base(volumes=[{"name": "v", "path": path}]), "mount path")
    for path in ("/data/cache", "/var/lib/connector"):
        assert parse_manifest(base(volumes=[{"name": "v", "path": path}])).volumes[0].path == path


def test_supersedes_shape_and_instances():
    rejects(base(supersedes=[{"npm": "a", "pypi": "b"}]), "exactly one")
    m = parse_manifest(base(instances="multiple", supersedes=[{"npm": "a"}]))
    assert m.instances == "multiple" and m.supersedes[0].key == ("npm", "a")


def test_requires_core_and_registry_name():
    rejects(base(requires_core="soon"), "version specifier")
    rejects(base(registry_name="noslash"), "registry_name")


def test_auth_alternatives():
    rejects(base(auth=[{"kind": "oauth", "when": {"provider": "x"}}]), "config.<name>")
    rejects(base(auth=[{"kind": "api_key", "when": {"config.nope": "x"}}]), "no such config")
    rejects(base(auth=[{"kind": "api_key", "oauth": {}}]), "only with kind oauth")
    rejects(base(auth=[]), "auth")


def test_manifest_is_frozen():
    m = parse_manifest(base())
    with pytest.raises(ValidationError):
        m.id = "other"  # type: ignore[misc]
    d = copy.deepcopy(m.to_json())
    assert isinstance(Manifest.model_validate(d), Manifest)


def test_yaml_aliases_and_size_refused():
    bomb = "a: &a [x, x]\nb: &b [*a, *a]\nc: [*b, *b]\n"
    with pytest.raises(ManifestInvalid, match="aliases"):
        parse_manifest(bomb)
    with pytest.raises(ManifestInvalid, match="larger than"):
        parse_manifest("x: " + "y" * 300_000)


@pytest.mark.parametrize("host", ["db.internal", "nas.lan", "printer.home.arpa", "localhost",
                                  "*.com", "app.localhost"])
def test_static_network_hosts_must_be_public_names(host):
    """M2a review #6: the same host rule as ``{config.x}`` values (``selfmcp_core.netdeny``)."""
    from selfmcp_core.connectors.manifest import Network

    with pytest.raises(ValueError):
        Network(egress="allow", hosts=[host])
    assert Network(egress="allow", hosts=["imap.example.com", "*.example.org"]).hosts
