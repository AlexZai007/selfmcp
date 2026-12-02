"""catalog300 shape and traps."""

from __future__ import annotations

import re

import pytest
from jsonschema import Draft202012Validator

from selfmcp_eval.fixture.catalog import (
    RENAME_FROM,
    RENAME_TO,
    SEND_TOOLS,
    SLOW_TOOL,
    TARGET_TOOL_COUNT,
    build_catalog,
)

NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def test_exactly_300_unique_tools() -> None:
    cat = build_catalog()
    names = [t.canonical for t in cat.tools]
    assert len(names) == TARGET_TOOL_COUNT == 300
    assert len(set(names)) == len(names)


def test_deterministic() -> None:
    assert [t.canonical for t in build_catalog().tools] == [
        t.canonical for t in build_catalog().tools]


def test_names_fit_hub_prefix_and_namespace_limit() -> None:
    for t in build_catalog().tools:
        assert len(t.namespace) <= 12, t.namespace
        assert NAME.match(t.name)
        assert len(f"mcp__self__{t.canonical}") <= 64, t.canonical


def test_schemas_are_valid_2020_12_objects() -> None:
    for t in build_catalog().tools:
        Draft202012Validator.check_schema(t.input_schema)
        assert t.input_schema["type"] == "object"


def test_traps_present() -> None:
    by = build_catalog().by_canonical()
    for name in ("media__veo_create", "img__imagen_run", "crm__upsert_contact",
                 "crmlegacy__contact_upsert", "chat__post_message", SLOW_TOOL, RENAME_FROM,
                 "calendar__create_event", "vidstore__upload_video"):
        assert name in by, name
    veo = by["media__veo_create"]
    assert "video" not in veo.description.lower()
    assert "veo-3" in veo.input_schema["properties"]["model"]["enum"]
    assert by[SLOW_TOOL].long_running
    address = by["crm__upsert_contact"].input_schema["properties"]["address"]
    assert address["type"] == "object" and "city" in address["required"]
    for send in SEND_TOOLS:
        assert by[send].effect == "send" and by[send].annotations is None


def test_negative_scenarios_have_no_matching_tool() -> None:
    text = " ".join(f"{t.canonical} {t.description}" for t in build_catalog().tools).lower()
    for word in ("flight", "taxi", "airline", "ride"):
        assert word not in text, word


def test_effects_map_covers_every_tool_and_the_renamed_one() -> None:
    cat = build_catalog()
    eff = cat.effects_map()
    listed = {f"{ns}__{n}" for ns, m in eff.items() for names in m.values() for n in names}
    assert {t.canonical for t in cat.tools} <= listed
    assert RENAME_TO in listed
    assert "post_message" in eff["chat"]["send"]


def test_hub_exposed_names_equal_canonical_names() -> None:
    """Predicates and transcripts use ``<ns>__<tool>``; the hub must expose exactly that
    (a tool named ``<ns>_...`` would be exposed without the prefix, ARCH §3.6)."""
    names = pytest.importorskip("selfmcp_server.tiering.names")
    cat = build_catalog()
    taken: set[str] = set()
    for t in cat.tools:
        exposed = names.exposed_name(t.namespace, t.name, taken=taken)
        taken.add(exposed)
        assert exposed == t.canonical, (t.canonical, exposed)
    from selfmcp_eval.fixture.catalog import renamed_tool

    rt = renamed_tool(cat.by_canonical()["units__convert"])
    assert names.exposed_name(rt.namespace, rt.name) == RENAME_TO
