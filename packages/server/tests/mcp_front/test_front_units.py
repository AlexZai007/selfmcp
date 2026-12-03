"""Front units without HTTP: normalize, client detection, instructions, service tools."""

from __future__ import annotations

import json

import pytest

from selfmcp_core.contracts import CatalogEntry, Resolution
from selfmcp_core.testing.fakes import principal
from selfmcp_server.mcp_front import client_detect, instructions, normalize
from selfmcp_server.mcp_front.overview import OverviewInput, build_overview
from selfmcp_server.mcp_front.server import FrontServer
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES, service_tool_defs


def entry(schema: dict) -> CatalogEntry:
    return CatalogEntry(1, "u_x", "x", "t", "x__t", "d", "d", schema, "read", [], [], "active",
                        "h", False, False, False, [])


# ------------------------------------------------------------------ normalize

def test_parse_call_tool_variants():
    p = normalize.parse_call_tool({"name": "a", "arguments": '{"k": 1}'})
    assert (p.name, p.arguments, p.fixes) == ("a", {"k": 1}, ["arguments_string"])
    p = normalize.parse_call_tool({"name": "a", "k": 1, "j": "x"})
    assert p.arguments == {"k": 1, "j": "x"} and p.fixes == ["hoisted_arguments"]
    p = normalize.parse_call_tool({"tool": "a", "args": {"k": 2}})
    assert p.name == "a" and p.arguments == {"k": 2}
    assert p.fixes == ["name_alias", "arguments_alias"]
    p = normalize.parse_call_tool({"name": "a"})
    assert p.arguments == {} and p.fixes == []
    assert normalize.parse_call_tool({"name": "a", "arguments": "{oops"}).error
    assert normalize.parse_call_tool({"name": "a", "arguments": [1]}).error


def test_coerce_and_validate():
    schema = {"type": "object", "properties": {
        "n": {"type": "integer"}, "f": {"type": "number"}, "b": {"type": "boolean"},
        "o": {"type": "object"}}, "required": ["n"]}
    args, fixes = normalize.coerce_args({"n": "3", "f": "1.5", "b": "true", "o": '{"a": 1}'},
                                        schema)
    assert args == {"n": 3, "f": 1.5, "b": True, "o": {"a": 1}} and fixes == ["coerced_types"]
    # doubtful strings are left alone (validation explains), never a crash or a non-JSON value
    for bad in ("²", "--5", "5-", "1e999", "-1e999", "nan", "inf", "0x10", " "):
        args, fixes = normalize.coerce_args({"n": bad, "f": bad}, schema)
        assert args == {"n": bad, "f": bad} and fixes == [], bad
    assert "n" in (normalize.validation_error(entry(schema), {"n": "²"}) or "")
    args, _ = normalize.coerce_args({"n": "-12", "f": "-.5e2"}, schema)
    assert args == {"n": -12, "f": -50.0}
    # a value already valid as a string is never rewritten
    mixed = {"type": "object", "properties": {"zip": {"type": ["string", "integer"]}}}
    assert normalize.coerce_args({"zip": "007"}, mixed) == ({"zip": "007"}, [])
    args, fixes = normalize.coerce_args({"arguments": {"n": 1}}, schema)
    assert args == {"n": 1} and fixes == ["unwrapped_arguments"]
    e = entry(schema)
    assert normalize.validation_error(e, {"n": 1}) is None
    assert "n" in (normalize.validation_error(e, {}) or "")
    # $secret refs validate as strings; the gateway decides about slots
    se = entry({"type": "object", "properties": {"key": {"type": "string"}}})
    assert normalize.validation_error(se, {"key": {"$secret": "item/field"}}) is None
    # a broken upstream schema does not block the call
    assert normalize.validation_error(entry({"type": "nonsense"}), {"a": 1}) is None


def test_unknown_tool_result_lists_candidates():
    c = entry({"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]})
    r = normalize.unknown_tool_result("x_t", Resolution(None, "none", [c]))
    assert r.is_error and "x__t: q:string (required)" in r.content[0]["text"]
    assert r.structured["candidates"][0]["name"] == "x__t"


# ------------------------------------------------------------------ client detection

@pytest.mark.parametrize(("name", "family"), [
    ("claude-code", "claude-code"), ("Claude Code", "claude-code"),
    ("claude-ai", "claude-web"), ("codex-mcp-client", "codex"), ("cursor", None), (None, None)])
def test_family_from_client_info(name, family):
    assert client_detect.family_from_client_info(name) == family


def test_detect_order():
    d = client_detect.detect(override="full", client_info_name="codex-mcp-client")
    assert (d.family, d.mode, d.source) == ("codex", "full", "override")
    d = client_detect.detect(redirect_uri="https://claude.ai/api/mcp/auth_callback",
                             client_info_name="claude-code")
    assert (d.family, d.mode, d.source) == ("claude-web", "compact", "oauth_client")
    d = client_detect.detect(client_info_name="claude-code")
    assert (d.family, d.mode) == ("claude-code", "full")
    assert client_detect.detect().mode == "compact"


def test_detection_never_overrides_credential_family():
    p = principal(family="codex")
    assert client_detect.effective_family(p, "claude-code") == "codex"
    p = principal(family="other")
    assert client_detect.effective_family(p, "claude-code") == "claude-code"


# ------------------------------------------------------------------ instructions

@pytest.mark.parametrize("family", ["claude-code", "codex", "claude-web", "other"])
def test_instructions_budget_and_headline(family):
    text = instructions.render_instructions(
        family=family, capability_map="\n".join(f"svc{i} - video / видео (3 tools)"
                                                for i in range(40)),
        n_services=40, profile_summary="profile sentence. " * 500,
        skills=[(f"skill{i}", "when asked " * 5) for i in range(30)], canary="CANARY-123")
    assert len(text) <= instructions.budget(family)
    head = text[:512]
    for rule in instructions.RULES:
        assert rule in head
    assert "Vault: unlocked." in head and "CANARY-123" in text


def test_instructions_without_canary_has_none():
    text = instructions.render_instructions(family="codex", capability_map="", n_services=0)
    assert "Canary" not in text and "0 connected services" in text


# ------------------------------------------------------------------ service tools

def test_service_tools_exact_shape():
    defs = service_tool_defs("media - video / видео (2 tools)")
    assert [d["name"] for d in defs] == list(SERVICE_TOOL_NAMES) == [
        "overview", "search_tools", "get_tool", "call_tool", "connect", "status", "get_skill"]
    by = {d["name"]: d for d in defs}
    assert by["search_tools"]["description"].endswith("Connected: media - video / видео (2 tools)")
    assert by["search_tools"]["inputSchema"]["required"] == ["query"]
    assert by["search_tools"]["inputSchema"]["properties"]["limit"] == {
        "type": "integer", "minimum": 1, "maximum": 20, "default": 8}
    assert by["call_tool"]["inputSchema"]["required"] == ["name"]
    assert by["connect"]["inputSchema"]["properties"]["reason"]["maxLength"] == 200
    assert by["overview"]["description"].startswith("SelfMCP (owner's hub):")
    assert all(d["_meta"]["anthropic/alwaysLoad"] for d in defs)
    long_map = "x" * 5000
    assert len(service_tool_defs(long_map)[1]["description"]) < 1300


def test_overview_identity_is_server_rendered():
    p = principal(family="codex", label="my laptop")
    text, data = build_overview(OverviewInput(principal=p, profile_summary="P" * 9000,
                                              capability_map="media - video (1 tool)"))
    # F10 / IMP-6: the client label is display data and never reaches the identity line.
    assert text.startswith("You are talking to the OWNER through ")
    assert "my laptop" not in text and "device unknown" in text.splitlines()[0]
    assert len(text) <= 6000 and data["principal"]["kind"] == "owner"


async def test_service_tool_failure_is_tool_error():
    class Broken:
        def require(self, name):
            raise RuntimeError("boom")

        calllog = None

    front = FrontServer(lambda: Broken())
    r = await front.call(principal(), "overview", {}, protocol_version="2026-07-28")
    assert r.is_error and json.dumps(r.structured) == '{"error": "internal_error"}'


async def test_service_tool_through_call_tool_is_logged_as_call_tool():
    from selfmcp_core.testing.fakes import FakeCallLog

    class Services:
        calllog = FakeCallLog()
        profile = None

        def require(self, name):
            raise AssertionError(name)

    svc = Services()
    front = FrontServer(lambda: svc)
    r = await front.call(principal(), "call_tool", {"tool": "get_skill"},
                         protocol_version="2026-07-28")
    assert not r.is_error and "No skills yet" in r.content[0]["text"]
    (rec,) = svc.calllog.records
    assert (rec.tool, rec.via, rec.tier) == ("get_skill", "call_tool", "service")
    assert "name_alias" in rec.normalize_fixes
    await front.call(principal(), "get_skill", {}, protocol_version="2026-07-28")
    assert svc.calllog.records[-1].via == "direct" and svc.calllog.records[-1].normalize_fixes == []
