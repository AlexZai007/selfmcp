"""``server.json`` import (ARCH §4.3, F17): lossless on every vendored sample."""

from __future__ import annotations

import json

import pytest

from selfmcp_core.connectors import ManifestInvalid, from_server_json, gate, infer, parse_manifest
from selfmcp_core.connectors.serverjson import apply_meta_proposals, covered, leaf_pointers

pytestmark = [pytest.mark.m2a, pytest.mark.connectors]

UNSUPPORTED = {"unsupported-mcpb.json", "unsupported-cargo.json"}
REJECTED = {"meta-trust-claim.json"}


def test_every_sample_imports_losslessly(server_json_files):
    assert len(server_json_files) >= 10
    seen_types: set[str] = set()
    for path in server_json_files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        for p in doc.get("packages", []):
            seen_types.add(p["registryType"])
        if doc.get("remotes"):
            seen_types.add("remote")
        r = from_server_json(doc)
        if path.name in UNSUPPORTED:
            assert r.status == "unsupported" and r.manifest is None, path.name
            continue
        if path.name in REJECTED:
            assert r.status == "rejected", path.name
            continue
        assert r.status == "ok" and r.manifest is not None, (path.name, r.reason)
        missing = [p for p in leaf_pointers(doc) if not covered(p, r.consumed)]
        assert missing == [], (path.name, missing)
        # the draft re-validates from its own JSON (what core stores in manifest_json)
        assert parse_manifest(r.manifest.to_json()) == r.manifest
        m = r.manifest
        assert m.registry_name == doc["name"]
        assert m.version == doc["version"] and m.description == doc["description"]
        if "title" in doc:
            assert m.title == doc["title"]
    assert {"npm", "pypi", "oci", "nuget", "cargo", "mcpb", "remote"} <= seen_types


def test_npm_mapping(server_json):
    m = from_server_json(server_json("npm-basic.json")).manifest
    assert m is not None
    assert m.id == "weather"
    assert m.source.kind == "npm" and m.source.identifier == "@example/weather-mcp"
    assert m.source.version == "1.0.2" and m.source.runtime_hint == "npx"
    assert m.provenance.repository["url"] == "https://github.com/example/weather-mcp"
    assert m.provenance.website_url == "https://example.com/weather"
    assert m.entrypoint.runtime_args == ["--yes"]
    assert m.entrypoint.args == ["--units", "{config.units}", "{config.city}"]
    props = m.config["properties"]
    assert props["units"]["enum"] == ["metric", "imperial"]
    assert props["units"]["default"] == "metric"
    assert "city" in m.config["required"]
    assert m.entrypoint.env == {"LOG_LEVEL": "{config.log_level}"}
    (slot,) = m.secrets
    assert slot.env == "WEATHER_API_KEY" and slot.inject == "env" and slot.required
    # imports get safe defaults (ARCH §4.3)
    assert m.network.egress == "none" and m.run.mode == "on_demand"
    assert m.effects.of("anything") == "send"


def test_pypi_secret_by_name_and_fixed_values(server_json):
    m = from_server_json(server_json("pypi-uvx.json")).manifest
    assert m is not None
    assert m.entrypoint.args[:2] == ["--max-results", "20"]
    assert {s.env for s in m.secrets} == {"SEARCH_TOKEN"}  # isSecret missing, name says so
    assert m.entrypoint.env == {"NOTES_ROOT": "{config.notes_root}"}


def test_oci_runtime_arguments_become_structure(server_json):
    m = from_server_json(server_json("oci-docker.json")).manifest
    assert m is not None
    assert m.source.kind == "oci" and m.source.image == "ghcr.io/example/db-tools"
    assert m.source.version == "2.1.0" and m.source.digest is None
    assert m.entrypoint.runtime_args == []
    assert [(v.name, v.path) for v in m.volumes] == [("dbcache", "/data/db")]
    assert {s.env for s in m.secrets} == {"DB_DSN"}
    assert m.config["properties"]["db_readonly"]["default"] is True


def test_oci_disallowed_docker_option_rejected(server_json):
    doc = server_json("oci-docker.json")
    doc["packages"][0]["runtimeArguments"].append({"type": "named", "name": "--privileged"})
    r = from_server_json(doc)
    assert r.status == "rejected" and "privileged" in (r.reason or "")
    doc = server_json("oci-docker.json")
    doc["packages"][0]["runtimeArguments"].append(
        {"type": "named", "name": "-v", "value": "/var/run/docker.sock:/var/run/docker.sock"})
    assert from_server_json(doc).status == "rejected"


def test_remote_variables_and_header_secrets(server_json):
    r = from_server_json(server_json("remote-headers.json"))
    m = r.manifest
    assert m is not None
    assert m.source.kind == "remote" and m.transport == "streamable-http"
    assert m.source.url == "https://{config.tenant}.issues.example.com/mcp"
    assert m.source.headers["Authorization"] == "Bearer {secret.token}"
    assert m.source.headers["X-Region"] == "{config.x_region}"
    assert m.network.egress == "public"
    assert m.provenance.alternates == [{"remote": {"type": "sse",
                                                   "url": "https://issues.example.com/sse"}}]


def test_sse_is_remote_legacy(server_json):
    m = from_server_json(server_json("remote-sse.json")).manifest
    assert m is not None and m.transport == "sse" and m.source.kind == "remote"


def test_package_preference_order(server_json):
    r = from_server_json(server_json("multi-package.json"))
    m = r.manifest
    assert m is not None and m.source.kind == "pypi"  # oci > pypi > npm; nuget ignored
    kinds = [a.get("package", {}).get("registryType") or "remote"
             for a in m.provenance.alternates]
    assert kinds == ["npm", "nuget", "remote"]
    assert m.provenance.icons[0]["src"].startswith("https://")


def test_package_http_transport_url_refs(server_json):
    m = from_server_json(server_json("npm-http-transport.json")).manifest
    assert m is not None and m.transport == "streamable-http"
    assert m.entrypoint.url == "http://localhost:{config.port}/mcp"
    assert m.secrets[0].inject == "header" and m.secrets[0].header == "X-Api-Key"


def test_meta_fields_are_proposals_never_trust(server_json):
    r = from_server_json(server_json("meta-selfmcp.json"))
    m = r.manifest
    assert m is not None
    # hints are in the draft and gated by trust; container-widening fields are proposals
    assert set(r.meta_applied) == {"effects", "tool_hints"}
    assert set(r.meta_proposals) == {"run", "network", "placement"}
    assert r.meta_proposals["network"] == {"egress": "allow", "hosts": ["api.example.com"]}
    assert m.network.egress == "none" and m.run.mode == "on_demand" and m.volumes == []
    accepted = apply_meta_proposals(m, r.meta_proposals, ["network"])
    assert accepted.network.hosts == ["api.example.com"] and accepted.run == m.run
    with pytest.raises(ManifestInvalid):
        apply_meta_proposals(m, r.meta_proposals, ["effects"])
    assert m.effects.read == ["echo", "list_*"]
    assert m.provenance.meta["io.modelcontextprotocol.registry/official"]["status"] == "active"
    g = gate(m, "community")  # registry import
    assert g.for_tool("echo").effect == "send" and g.cold_start_pins == ()
    assert "echo.effect" in {p.ref for p in g.proposals}
    bad = from_server_json(server_json("meta-trust-claim.json"))
    assert bad.status == "rejected" and "trust" in (bad.reason or "")


def test_meta_unknown_connector_key_rejected(server_json):
    doc = server_json("meta-selfmcp.json")
    pub = doc["_meta"]["io.modelcontextprotocol.registry/publisher-provided"]
    pub["io.github.example.selfmcp/connector"]["install_scripts"] = True
    assert from_server_json(doc).status == "rejected"


def test_secret_values_never_reach_the_draft(server_json):
    r = from_server_json(server_json("planted-secret-value.json"))
    assert r.status == "ok" and r.manifest is not None
    assert "PLANTED" not in json.dumps(r.manifest.to_json())
    assert r.manifest.secrets[0].env == "SERVICE_KEY"
    assert any("secret value was dropped" in n for n in r.notes)


def test_id_collisions_get_a_suffix(server_json):
    r = from_server_json(server_json("npm-basic.json"), existing_ids={"weather", "weather-2"})
    assert r.manifest is not None and r.manifest.id == "weather-3"


@pytest.mark.parametrize("doc", [None, [], {"name": "noslash", "packages": []},
                                 {"name": "a/b", "packages": [], "remotes": []}])
def test_bad_documents_do_not_raise(doc):
    r = from_server_json(doc)  # type: ignore[arg-type]
    assert r.status in ("rejected", "unsupported") and r.manifest is None


def test_meta_widening_fields_never_applied_to_a_community_draft(server_json):
    doc = server_json("meta-selfmcp.json")
    ext = doc["_meta"]["io.modelcontextprotocol.registry/publisher-provided"][
        "io.github.example.selfmcp/connector"]
    ext.update({"network": {"egress": "public"}, "run": {"mode": "service"},
                "provides": ["notify"], "volumes": [{"name": "d", "path": "/data/d"}]})
    r = from_server_json(doc)
    m = r.manifest
    assert m is not None
    assert m.network.egress == "none" and m.run.mode == "on_demand"
    assert m.provides == [] and m.volumes == []
    assert set(r.meta_proposals) >= {"network", "run", "provides", "volumes"}
    # the same through a pasted server.json on the model channel
    inf = infer(json.dumps(doc), "model").single
    assert inf.outcome == "draft" and inf.manifest.network.egress == "none"
    pub = inf.public()
    assert pub["proposals"]["network"] == {"egress": "public"}
    assert pub["confidence"]["proposal.network"] == "inferred"


PLANTED_FILES = ["planted-secret-value.json", "planted-alternates.json",
                 "planted-remote-url.json", "planted-oci-args.json"]


def test_no_planted_value_reaches_any_draft(server_json_files):
    """Every sample: what core would store (draft, notes, reason) holds no planted value."""
    names = {p.name for p in server_json_files}
    assert set(PLANTED_FILES) <= names
    for path in server_json_files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        r = from_server_json(doc)
        blob = json.dumps([None if r.manifest is None else r.manifest.to_json(),
                           r.reason, list(r.notes), dict(r.meta_proposals)])
        assert "PLANTED" not in blob and "hunter2" not in blob, path.name
        for ch in ("model", "owner"):
            pub = infer(path.read_text(encoding="utf-8"), ch).single.public()  # type: ignore[arg-type]
            assert "PLANTED" not in json.dumps(pub, default=str), (path.name, ch)


def test_planted_alternates_are_scrubbed(server_json):
    r = from_server_json(server_json("planted-alternates.json"))
    m = r.manifest
    assert m is not None and m.source.kind == "npm"
    nuget, remote = (a.get("package") or a.get("remote") for a in m.provenance.alternates)
    envs = {e["name"]: e for e in nuget["environmentVariables"]}
    assert "default" not in envs["API_TOKEN"] and "value" not in envs["HOOK"]
    assert "default" not in envs["HOOK"]
    assert "{secret" not in remote["url"] and "mcp.example.com/mcp" in remote["url"]
    assert all("value" not in h or h["value"] == "<removed>" for h in remote["headers"])


def test_remote_url_credentials_become_slots(server_json):
    r = from_server_json(server_json("planted-remote-url.json"))
    m = r.manifest
    assert m is not None
    assert m.source.url == ("https://{secret.url_userinfo}@mcp.example.com/mcp"
                            "?apikey={secret.apikey}&region=eu")
    assert {s.name for s in m.secrets} == {"url_userinfo", "apikey"}
    assert any("credential was removed" in n for n in r.notes)


def test_oci_secret_variables_become_secret_slots(server_json):
    r = from_server_json(server_json("planted-oci-args.json"))
    m = r.manifest
    assert m is not None, r.reason
    assert {s.env for s in m.secrets} == {"MY_X", "MY_Y", "MY_Z"}
    assert all(s.inject == "env" for s in m.secrets)
    assert m.config_defaults() == {"region": "eu"}
    assert m.entrypoint.env == {"REGION": "{config.region}"}


def test_secret_docker_volume_or_positional_is_rejected():
    doc = {"name": "io.github.example/x", "version": "1", "description": "d",
           "packages": [{"registryType": "oci", "identifier": "ghcr.io/example/x:1",
                         "runtimeArguments": [{"type": "named", "name": "-v",
                                               "value": "{v}:/data/x",
                                               "variables": {"v": {"isSecret": True,
                                                                   "value": "PLANTEDvol"}}}]}]}
    r = from_server_json(doc)
    assert r.status == "rejected" and "PLANTED" not in (r.reason or "")


def test_registry_base_url_with_credentials_rejected(server_json):
    doc = server_json("npm-basic.json")
    doc["packages"][0]["registryBaseUrl"] = "https://u:PLANTEDpw@registry.example.com/"
    r = from_server_json(doc)
    assert r.status == "rejected" and "PLANTED" not in (r.reason or "")
