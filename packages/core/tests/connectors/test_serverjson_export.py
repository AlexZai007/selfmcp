"""``server.json`` export (ARCH §4.3, ADR 0037): export -> import is lossless on every
vendored sample, and nothing that looks like a secret is ever written."""

from __future__ import annotations

import json
from typing import Any

import pytest

from selfmcp_core.connectors import Manifest, from_server_json, parse_manifest, to_server_json
from selfmcp_core.connectors.serverjson import (
    DEFAULT_SCHEMA_URL,
    PUBLISHER_PROVIDED,
    apply_meta_proposals,
    round_trip_loss,
)

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]

NOT_IMPORTABLE = {"unsupported-mcpb.json", "unsupported-cargo.json", "meta-trust-claim.json"}
META_KEY = "io.github.example.selfmcp/connector"
TOKEN = "ghp_FAKEFAKEFAKEFAKEFAKE0123456789abcd"  # a fake, for the scanner


def _imported(doc: dict[str, Any], *, accept: bool) -> Manifest:
    r = from_server_json(doc)
    assert r.status == "ok" and r.manifest is not None, r.reason
    if accept:
        return apply_meta_proposals(r.manifest, r.meta_proposals, list(r.meta_proposals))
    return r.manifest


def _published(m: Manifest) -> Manifest:
    """``m`` without the registry-owned ``_meta`` keys: an export never writes those."""
    data = m.to_json()
    meta = (data.get("provenance") or {}).get("meta") or {}
    if set(meta) - {PUBLISHER_PROVIDED}:
        data["provenance"]["meta"] = {k: v for k, v in meta.items() if k == PUBLISHER_PROVIDED}
    return parse_manifest(data)


def _manifest(**kw: Any) -> Manifest:
    base: dict[str, Any] = {
        "schema": "selfmcp.connector/v1", "id": "demo", "title": "Demo",
        "description": "A demo connector.", "version": "1.0.0",
        "registry_name": "io.github.example/demo",
        "source": {"kind": "npm", "identifier": "example-demo", "version": "1.0.0"}}
    base.update(kw)
    return parse_manifest(base)


@pytest.mark.parametrize("accept", [False, True], ids=["draft", "proposals-accepted"])
def test_every_sample_round_trips_losslessly(server_json_files, accept):
    done = 0
    for path in server_json_files:
        if path.name in NOT_IMPORTABLE:
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        first = _imported(doc, accept=accept)
        exp = to_server_json(first)
        assert exp.status == "ok" and exp.document is not None, (path.name, exp.reason)
        assert exp.lost == () and exp.lossless, (path.name, exp.lost)
        # the document is plain JSON and imports back to the very same manifest
        again = _imported(json.loads(json.dumps(exp.document)), accept=True)
        assert again == _published(first), path.name
        assert again.hash == _published(first).hash, path.name
        if path.name != "meta-selfmcp.json":  # the one sample with a registry-owned key
            assert _published(first) == first, path.name
        # exporting again changes nothing (a fixed point)
        assert to_server_json(again).document == exp.document, path.name
        for key in ("name", "description", "version"):
            assert exp.document[key] == doc[key], (path.name, key)
        done += 1
    assert done >= 12


def test_export_never_carries_a_planted_value(server_json_files):
    for path in server_json_files:
        r = from_server_json(json.loads(path.read_text(encoding="utf-8")))
        if r.manifest is None:
            continue
        exp = to_server_json(r.manifest)
        blob = json.dumps([exp.document, exp.reason, exp.lost, exp.warnings])
        assert "PLANTED" not in blob and "hunter2" not in blob, path.name


def test_npm_document_shape(server_json):
    doc = to_server_json(_imported(server_json("npm-basic.json"), accept=False)).document
    assert doc is not None
    assert list(doc)[:5] == ["$schema", "name", "title", "description", "version"]
    assert doc["websiteUrl"] == "https://example.com/weather"
    assert doc["repository"]["subfolder"] == "server"
    (pkg,) = doc["packages"]
    assert pkg["registryType"] == "npm" and pkg["identifier"] == "@example/weather-mcp"
    assert pkg["version"] == "1.0.2" and pkg["runtimeHint"] == "npx"
    assert pkg["registryBaseUrl"] == "https://registry.npmjs.org"
    assert pkg["transport"] == {"type": "stdio"}
    assert pkg["runtimeArguments"] == [{"type": "named", "name": "--yes"}]
    assert pkg["packageArguments"] == [
        {"type": "named", "name": "--units", "valueHint": "units", "description": "Units",
         "choices": ["metric", "imperial"], "default": "metric"},
        {"type": "positional", "valueHint": "city", "description": "Default city",
         "isRequired": True}]
    assert pkg["environmentVariables"] == [
        {"name": "LOG_LEVEL", "description": "Log level", "default": "info"},
        {"name": "WEATHER_API_KEY", "description": "API key", "isRequired": True,
         "isSecret": True}]
    assert "_meta" not in doc and "remotes" not in doc


def test_oci_volumes_and_env(server_json):
    doc = to_server_json(_imported(server_json("oci-docker.json"), accept=False)).document
    assert doc is not None
    (pkg,) = doc["packages"]
    assert pkg["identifier"] == "ghcr.io/example/db-tools:2.1.0" and "version" not in pkg
    assert pkg["runtimeArguments"] == [{"type": "named", "name": "-v",
                                        "value": "dbcache:/data/db"}]
    envs = {e["name"]: e for e in pkg["environmentVariables"]}
    assert envs["DB_DSN"]["isSecret"] is True and "value" not in envs["DB_DSN"]
    assert envs["DB_READONLY"] == {"name": "DB_READONLY", "description": "Read only",
                                   "format": "boolean", "default": "true"}
    assert "_meta" not in doc  # a volume with default size needs no _meta


def test_oci_digest_and_sized_volume():
    m = _manifest(source={"kind": "oci", "image": "ghcr.io/example/demo", "version": "1.2",
                          "digest": "sha256:" + "a" * 64},
                  volumes=[{"name": "state", "path": "/data/state", "size_mb": 500,
                            "backup": True}])
    exp = to_server_json(m)
    assert exp.lossless, (exp.reason, exp.lost)
    assert exp.document["packages"][0]["identifier"] == (  # type: ignore[index]
        "ghcr.io/example/demo:1.2@sha256:" + "a" * 64)
    fields = exp.document["_meta"][PUBLISHER_PROVIDED][META_KEY]  # type: ignore[index]
    assert fields == {"volumes": [{"name": "state", "path": "/data/state", "size_mb": 500,
                                   "backup": True}]}


def test_remote_templates_become_variables(server_json):
    doc = to_server_json(_imported(server_json("remote-headers.json"), accept=False)).document
    assert doc is not None
    first, alt = doc["remotes"]
    assert alt == {"type": "sse", "url": "https://issues.example.com/sse"}
    assert first["url"] == "https://{tenant}.issues.example.com/mcp"
    assert first["variables"] == {"tenant": {"description": "Tenant name", "isRequired": True}}
    auth, region = sorted(first["headers"], key=lambda h: h["name"])
    assert auth["value"].startswith("Bearer {") and "secret." not in auth["value"]
    (var,) = auth["variables"].values()
    assert var == {"description": "Token", "isRequired": True, "isSecret": True}
    assert region == {"name": "X-Region", "description": "Region", "choices": ["eu", "us"],
                      "default": "eu"}


def test_remote_url_slots_are_variables_without_values(server_json):
    m = _imported(server_json("planted-remote-url.json"), accept=False)
    doc = to_server_json(m).document
    assert doc is not None
    (rem,) = doc["remotes"]
    assert rem["url"] == "https://{url_userinfo}@mcp.example.com/mcp?apikey={apikey}&region=eu"
    assert rem["variables"] == {"url_userinfo": {"isRequired": True, "isSecret": True},
                                "apikey": {"isRequired": True, "isSecret": True}}
    # a remote has no process list (the flag is for runner arguments only)
    assert not any(s.visible_in_process_list for s in m.secrets)


def test_package_transport_url_and_alternates_order(server_json):
    doc = to_server_json(_imported(server_json("npm-http-transport.json"), accept=False)).document
    assert doc is not None
    transport = doc["packages"][0]["transport"]
    assert transport["url"] == "http://localhost:{port}/mcp"
    assert transport["headers"] == [{"name": "X-Api-Key", "description": "Key",
                                     "isRequired": True, "isSecret": True}]
    # a templated port is not a credential: the import adds no slot for it
    m = _imported(server_json("npm-http-transport.json"), accept=False)
    assert [sl.name for sl in m.secrets] == ["x_api_key"]
    doc = to_server_json(_imported(server_json("multi-package.json"), accept=False)).document
    assert doc is not None
    # the chosen package goes first, so the import picks it again
    assert [p["registryType"] for p in doc["packages"]] == ["pypi", "npm", "nuget"]
    assert doc["remotes"] == [{"type": "streamable-http", "url": "https://files.example.com/mcp"}]
    assert doc["icons"][0]["mimeType"] == "image/png"


def test_meta_carries_selfmcp_fields_and_only_publisher_keys(server_json):
    src = server_json("meta-selfmcp.json")
    exp = to_server_json(_imported(src, accept=False))
    draft = exp.document
    assert draft is not None
    # the registry's own block is not ours to publish (ARCH F17): dropped, said, not "lost"
    assert set(draft["_meta"]) == {PUBLISHER_PROVIDED}
    assert exp.lost == () and any("registry-owned" in w for w in exp.warnings)
    pub = draft["_meta"][PUBLISHER_PROVIDED]
    assert set(pub[META_KEY]) == {"effects", "tool_hints"}  # proposals were not accepted
    assert pub[META_KEY]["tool_hints"]["slow"] == {"timeout_s": 3000}
    assert pub["com.example.other/tool"] == {"anything": [1, 2]}
    full = to_server_json(_imported(src, accept=True)).document
    assert full is not None
    fields = full["_meta"][PUBLISHER_PROVIDED][META_KEY]
    assert set(fields) == {"effects", "tool_hints", "run", "network"}  # placement is default
    assert fields["network"] == {"egress": "allow", "hosts": ["api.example.com"]}
    assert fields["run"]["limits"]["memory_mb"] == 96
    assert not any("trust" in k for k in fields)


def test_service_connector_with_events_round_trips():
    """``events`` are valid only with the service run mode: the import checks ``_meta``
    proposals together, so a published service connector comes back whole."""
    m = _manifest(
        config={"type": "object", "properties": {"host": {"type": "string", "title": "host"}},
                "required": ["host"]},
        entrypoint={"args": ["--host", "{config.host}"]},
        secrets=[{"name": "api_token", "label": "API_TOKEN", "inject": "env",
                  "env": "API_TOKEN"}],
        run={"mode": "service", "limits": {"memory_mb": 200}},
        volumes=[{"name": "state", "path": "/var/lib/demo"}],
        network={"egress": "allow", "hosts": ["{config.host}", "203.0.113.0/24"]},
        events=[{"type": "message.received", "sensitive": True}],
        effects={"read": ["search"], "write": ["mark_*"]},
        auth=[{"kind": "interactive"}], provides=["notify"])
    exp = to_server_json(m)
    assert exp.lossless, (exp.reason, exp.lost)
    fields = exp.document["_meta"][PUBLISHER_PROVIDED][META_KEY]  # type: ignore[index]
    assert set(fields) == {"effects", "run", "volumes", "network", "events", "auth", "provides"}
    back = from_server_json(exp.document)  # type: ignore[arg-type]
    # the widening fields are still proposals for whoever imports the file
    assert back.manifest is not None and back.manifest.run.mode == "on_demand"
    assert set(back.meta_proposals) == {"run", "volumes", "network", "events", "auth",
                                        "provides"}
    assert round_trip_loss(m, exp.document) == ()  # type: ignore[arg-type]


def test_git_and_local_sources_are_unsupported():
    for source in ({"kind": "git", "url": "https://github.com/example/demo",
                    "commit": "a" * 40},
                   {"kind": "local", "path": "connectors/demo"}):
        exp = to_server_json(_manifest(source=source))
        assert exp.status == "unsupported" and exp.document is None
        assert source["kind"] in (exp.reason or "")


def test_name_namespace_and_org():
    m = _manifest(registry_name=None, effects={"read": ["x"]})
    missing = to_server_json(m)
    assert missing.status == "rejected" and "namespace" in (missing.reason or "")
    exp = to_server_json(m, namespace="io.github.example")
    assert exp.lossless and exp.document is not None, (exp.reason, exp.lost)
    assert exp.document["name"] == "io.github.example/demo"
    assert exp.document["$schema"] == DEFAULT_SCHEMA_URL
    assert META_KEY in exp.document["_meta"][PUBLISHER_PROVIDED]
    # outside io.github.<org> the _meta key needs an explicit org
    other = to_server_json(m, namespace="com.example")
    assert other.status == "rejected" and "org" in (other.reason or "")
    exp = to_server_json(m, namespace="com.example", org="example-org")
    assert exp.lossless and exp.document is not None
    assert "io.github.example-org.selfmcp/connector" in exp.document["_meta"][PUBLISHER_PROVIDED]
    assert to_server_json(m, namespace="bad namespace").status == "rejected"
    assert to_server_json(m, namespace="com.example", org="a/b").status == "rejected"


@pytest.mark.parametrize("patch", [
    {"entrypoint": {"args": ["--token", "ghp_FAKEFAKEFAKEFAKEFAKE0123456789abcd"]}},
    {"entrypoint": {"env": {"DSN": "postgres://app:hunter2@db.example.com/app"}}},
    {"entrypoint": {"args": ["--header", "Authorization: Bearer abcdefgh12345678"]}},
    {"config": {"type": "object", "properties": {
        "seed": {"type": "string", "default": "sk-proj-FAKEFAKEFAKEFAKE0001"}}},
     "entrypoint": {"args": ["{config.seed}"]}},
    # a password a person chose looks like any word: the name is the only sign
    {"entrypoint": {"env": {"DB_PASSWORD": "Summer2026!"}}},
    {"entrypoint": {"env": {"API_TOKEN": "changeme"}}},
    {"entrypoint": {"args": ["--api-key", "plainvalue"]}},
    {"entrypoint": {"args": ["--api-key=plainvalue"]}},
    {"entrypoint": {"runtime_args": ["--env", "API_KEY=plainvalue"]}},
    {"transport": "streamable-http",
     "entrypoint": {"url": "http://localhost:8080/mcp", "headers": {"X-Api-Key": "plainvalue"}}},
    {"config": {"type": "object", "properties": {
        "db_password": {"type": "string", "default": "Summer2026!"}}},
     "entrypoint": {"env": {"DB_PASSWORD": "{config.db_password}"}}},
    {"config": {"type": "object", "properties": {
        "pw": {"type": "string", "default": "Summer2026!"}}},
     "entrypoint": {"args": ["--password", "{config.pw}"]}},
    # a token inside a longer value
    {"config": {"type": "object", "properties": {"h": {"type": "string"}}},
     "entrypoint": {"args": [f"--x=pw:{TOKEN}{{config.h}}"]}},
    {"entrypoint": {"args": ["--note", f"x {TOKEN} y"]}},
    {"entrypoint": {"env": {"OPTS": f"a=1;t={TOKEN}"}}},
    # value-like fields next to the value
    {"transport": "streamable-http", "entrypoint": {"url": "http://localhost:8080/mcp"},
     "secrets": [{"name": "bot", "label": "Bot", "inject": "header", "header": "X-Bot",
                  "prefix": f"{TOKEN} "}]},
    {"config": {"type": "object", "properties": {
        "mode": {"type": "string", "enum": ["a", TOKEN]}}},
     "entrypoint": {"args": ["{config.mode}"]}},
    {"config": {"type": "object", "properties": {
        "mode": {"type": "string", "x-placeholder": TOKEN}}},
     "entrypoint": {"args": ["{config.mode}"]}},
    {"config": {"type": "object", "properties": {
        "mode": {"type": "string", "description": f"e.g. {TOKEN}"}}},
     "entrypoint": {"args": ["{config.mode}"]}},
    # copied from provenance
    {"provenance": {"alternates": [{"package": {
        "registryType": "pypi", "identifier": "example-demo",
        "environmentVariables": [{"name": "GH", "value": TOKEN}]}}]}},
    {"provenance": {"alternates": [{"package": {
        "registryType": "pypi", "identifier": "example-demo",
        "environmentVariables": [{"name": "API_KEY", "isSecret": True,
                                  "default": "plainvalue"}]}}]}},
    {"provenance": {"alternates": [{"remote": {
        "type": "sse", "url": "https://u:hunter2@mcp.example.com/sse"}}]}},
    {"provenance": {"meta": {PUBLISHER_PROVIDED: {"com.example.other/tool": {"token": TOKEN}}}}},
    {"provenance": {"website_url": "https://u:hunter2@example.com"}},
    {"provenance": {"repository": {"url": "https://u:hunter2@example.com/r", "source": "x"}}},
    {"provenance": {"schema_url": f"https://example.com/s.json?token={TOKEN}"}},
    {"provenance": {"icons": [{"src": f"https://example.com/i.png#{TOKEN}"}]}},
    # SelfMCP-only fields under _meta
    {"effects": {"read": [TOKEN]}},
], ids=["arg", "env-url", "header-arg", "config-default", "env-name", "env-name-2", "flag-name",
        "flag-eq", "runtime-pair", "header-name", "named-config-default",
        "flag-config-default", "embedded-arg", "embedded-words", "embedded-env", "slot-prefix",
        "enum", "placeholder", "description", "alt-value", "alt-secret-default",
        "alt-url", "foreign-meta", "website", "repository", "schema", "icon",
        "meta-fields"])
def test_secret_looking_literals_are_refused(patch):
    exp = to_server_json(_manifest(**patch))
    assert exp.status == "rejected" and exp.document is None, exp.document
    blob = json.dumps([exp.reason, exp.lost, exp.warnings])
    assert "FAKE" not in blob and "hunter2" not in blob and "abcdefgh" not in blob
    assert "Summer" not in blob and "changeme" not in blob and "plainvalue" not in blob
    assert "secret" in (exp.reason or "") or "credential" in (exp.reason or "")


def test_removed_marks_in_alternates_warn(server_json):
    """``<removed>`` stands where an import dropped a secret: not a secret, but not
    publishable as it is either."""
    exp = to_server_json(_imported(server_json("planted-alternates.json"), accept=False))
    assert exp.status == "ok" and any("<removed>" in w for w in exp.warnings)


def test_a_registry_owned_meta_secret_never_leaves():
    """Registry-owned ``_meta`` keys are dropped, so nothing in them is published."""
    exp = to_server_json(_manifest(provenance={"meta": {
        "io.modelcontextprotocol.registry/official": {"token": TOKEN}}}))
    assert exp.status == "ok" and exp.document is not None
    assert "FAKE" not in json.dumps([exp.document, exp.warnings, exp.lost])
    assert "_meta" not in exp.document and exp.lost == ()


@pytest.mark.parametrize("patch", [
    {"entrypoint": {"env": {"USE_AUTH": "true", "TOKEN_TYPE": "bearer", "LOG_LEVEL": "info"}}},
    {"entrypoint": {"args": ["--auth-mode", "oauth", "--no-auth", "--dir", "/data/files"]}},
    {"config": {"type": "object", "properties": {"k": {"type": "string"}}},
     "entrypoint": {"args": ["--api-key", "{config.k}"]}},
    {"secrets": [{"name": "k", "label": "K", "inject": "arg"}],
     "entrypoint": {"args": ["--header", "Authorization: Bearer {secret.k}"]}},
], ids=["env", "args", "config-ref", "secret-ref"])
def test_ordinary_literals_are_not_refused(patch):
    exp = to_server_json(_manifest(**patch))
    assert exp.status == "ok", exp.reason


def test_transport_url_config_needs_a_home():
    """A package transport URL can only refer to an argument or variable (``{port}``)."""
    cfg = {"type": "object", "properties": {"port": {"type": "number", "title": "port"}}}
    url = {"url": "http://localhost:{config.port}/mcp"}
    orphan = to_server_json(_manifest(transport="streamable-http", config=cfg, entrypoint=url))
    assert orphan.status == "unsupported" and "port" in (orphan.reason or "")
    homed = to_server_json(_manifest(transport="streamable-http", config=cfg,
                                     entrypoint={**url, "args": ["--port", "{config.port}"]}))
    assert homed.lossless, (homed.reason, homed.lost)
    # the import no longer turns an undefined {port} into a secret slot
    doc = dict(homed.document or {})
    doc["packages"] = [{**doc["packages"][0], "packageArguments": []}]
    back = from_server_json(doc)
    assert back.manifest is not None and not back.manifest.secrets
    assert back.manifest.entrypoint.url == "http://localhost:{port}/mcp"
    assert any("transport/url" in n for n in back.notes)


def test_fields_without_a_home_are_reported_not_hidden():
    m = _manifest(
        id="renamed", publisher={"name": "Example"}, instances="multiple",
        account_kind="mailbox", requires_core=">=0.2",
        source={"kind": "pypi", "identifier": "example-demo", "version": "1.0.0",
                "lock": "uv.lock"},
        entrypoint={"command": "python"},
        secrets=[{"name": "session", "label": "Session", "inject": "file", "output": True}])
    exp = to_server_json(m)
    assert exp.status == "ok" and not exp.lossless
    assert {"id", "publisher", "instances", "account_kind", "requires_core", "source.lock",
            "entrypoint.command", "secrets.session"} <= set(exp.lost)


def test_slot_names_survive_when_the_env_name_differs():
    m = _manifest(
        secrets=[{"name": "bot", "label": "Bot token", "inject": "header",
                  "header": "Authorization", "prefix": "Bearer "},
                 {"name": "db", "label": "Database", "inject": "env", "env": "DATABASE_URL"}],
        source={"kind": "npm", "identifier": "example-demo", "version": "1.0.0"},
        transport="streamable-http", entrypoint={"url": "http://localhost:8080/mcp"},
        auth=[{"kind": "oauth", "oauth": {"token_slot": "bot"}}])
    exp = to_server_json(m)
    assert exp.status == "ok" and exp.document is not None, exp.reason
    pkg = exp.document["packages"][0]
    assert pkg["transport"]["headers"][0]["value"] == "Bearer {bot}"
    assert pkg["environmentVariables"][0]["value"] == "{db}"
    back = _imported(dict(exp.document), accept=True)
    assert {s.name for s in back.secrets} == {"bot", "db"}  # auth.token_slot still resolves
    assert back.auth[0].oauth is not None and back.auth[0].oauth.token_slot == "bot"
    assert back.entrypoint.headers == {"Authorization": "Bearer {secret.bot}"}
    assert "auth" not in exp.lost


def test_long_description_warns():
    exp = to_server_json(_manifest(description="x" * 101))
    assert exp.status == "ok" and any("100" in w for w in exp.warnings)
