"""Trust from the source (ARCH §4.4a, ADR 0020 #2) and trust-gated hints (#3)."""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from selfmcp_core.connectors import (
    EMPTY_RELEASE,
    ManifestInvalid,
    ReleaseDigests,
    derive_trust,
    explain_trust,
    gate,
    is_trusted,
    parse_manifest,
)
from selfmcp_core.connectors.hints import UNREVIEWED_TAG_WEIGHT, UNTRUSTED_TIMEOUT_CAP_S
from selfmcp_core.contracts.connectors import SourceOrigin

pytestmark = [pytest.mark.m2a, pytest.mark.connectors, pytest.mark.security]

D1 = "a" * 64
D2 = "b" * 64
RELEASE = ReleaseDigests(connectors={"chatlink": D1}, catalog={"weather": D2})


def test_first_party_only_from_image_path_and_digest():
    o = SourceOrigin("image", path="/app/connectors/chatlink", digest=D1)
    assert derive_trust(o, RELEASE) == "first_party"
    assert derive_trust(o, RELEASE.__class__(connectors={"chatlink": D1.upper()})) == \
        "first_party"


@pytest.mark.parametrize("origin", [
    SourceOrigin("image", path="/app/connectors/chatlink", digest=D2),  # wrong digest
    SourceOrigin("image", path="/app/connectors/chatlink"),  # no digest
    SourceOrigin("image", path="/app/connectors/other", digest=D1),  # not in the release
    SourceOrigin("image", path="/app/connectors/../connectors/chatlink", digest=D1),
    SourceOrigin("image", path="/app/connectors/chatlink/../chatlink", digest=D1),
    SourceOrigin("image", path="/data/connectors/chatlink", digest=D1),
    SourceOrigin("image", path="/app/connectors/x/chatlink", digest=D1),
    SourceOrigin("image", path=None, digest=D1),
])
def test_image_origin_without_exact_match_is_user(origin):
    assert derive_trust(origin, RELEASE) == "user"


def test_no_release_list_means_no_first_party():
    o = SourceOrigin("image", path="/app/connectors/chatlink", digest=D1)
    assert derive_trust(o, EMPTY_RELEASE) == "user"
    assert derive_trust(SourceOrigin("image", path="/app/connectors/chatlink", digest=""),
                        ReleaseDigests(connectors={"chatlink": ""})) == "user"


@dataclass(frozen=True)
class _Origin(SourceOrigin):
    """``SourceOrigin`` plus the pending ``manifest_hash`` contract field."""

    manifest_hash: str | None = None


H1 = "c" * 64
CAT_RELEASE = ReleaseDigests(catalog={"weather": D2}, catalog_manifests={"weather": H1})
CAT = "/app/catalog/connectors/weather.yaml"


def test_curated_needs_catalog_file_pin_and_manifest_hash():
    assert derive_trust(_Origin("catalog", path=CAT, digest=D2, manifest_hash=H1),
                        CAT_RELEASE) == "curated"
    for bad in (
        _Origin("catalog", path=CAT, digest=D1, manifest_hash=H1),  # wrong pin
        _Origin("catalog", path=CAT, digest=D2, manifest_hash=D1),  # widened manifest
        _Origin("catalog", path=CAT, digest=D2),  # no manifest hash
        SourceOrigin("catalog", path=CAT, digest=D2),  # contract without the field
        _Origin("catalog", path="catalog/connectors/weather.yaml", digest=D2, manifest_hash=H1),
        _Origin("catalog", path="/data/connectors/src/x/abc/catalog/connectors/weather.yaml",
                digest=D2, manifest_hash=H1),  # look-alike path inside an upload
        _Origin("catalog", path="/app/catalog/other/weather.yaml", digest=D2, manifest_hash=H1),
        _Origin("catalog", path="/app/catalog/connectors/../connectors/weather.yaml",
                digest=D2, manifest_hash=H1),
    ):
        assert derive_trust(bad, CAT_RELEASE) == "community", bad
    # a release without manifest hashes grants no curated trust
    assert derive_trust(_Origin("catalog", path=CAT, digest=D2, manifest_hash=H1),
                        RELEASE) == "community"


@pytest.mark.parametrize("kind,want", [
    ("registry", "community"), ("paste", "community"), ("git", "community"),
    ("upload", "user"), ("ai", "ai"),
])
def test_other_origins(kind, want):
    assert derive_trust(SourceOrigin(kind, path="/app/connectors/chatlink", digest=D1),
                        RELEASE) == want


def test_reasons_are_given():
    d = explain_trust(SourceOrigin("git"), RELEASE)
    assert d.trust == "community" and "not verified" in d.reason


def test_release_digests_load(tmp_path):
    p = tmp_path / "release.json"
    p.write_text(json.dumps({"connectors": {"chatlink": D1}, "catalog": {},
                             "catalog_manifests": {"weather": H1}}))
    assert ReleaseDigests.load(p).connectors == {"chatlink": D1}
    assert ReleaseDigests.load(p).catalog_manifests == {"weather": H1}
    with pytest.raises(ValueError):
        ReleaseDigests.from_json({"connectors": {"x": 1}})


def test_derive_trust_never_reads_the_manifest():
    import inspect

    from selfmcp_core.connectors import trust as mod
    params = inspect.signature(mod.derive_trust).parameters
    assert list(params) == ["origin", "release"]


# ------------------------------------------------------------ the PLAN acceptance case

def test_claims_first_party_rejected_then_community_with_everything_send(manifest_text):
    with pytest.raises(ManifestInvalid) as e:
        parse_manifest(manifest_text("claims-first-party.yaml"))
    assert e.value.code == "trust_claim"

    m = parse_manifest(manifest_text("no-claim.yaml"))
    trust = derive_trust(SourceOrigin("git", digest="0123456789abcdef" * 4), RELEASE)
    assert trust == "community" and not is_trusted(trust)
    g = gate(m, trust)
    assert not g.badge
    assert g.cold_start_pins == ()
    for tool in ("lookup", "anything", "read_all"):
        h = g.for_tool(tool)
        assert h.effect == "send"
        assert not h.cold_start_pin
    assert g.for_tool("lookup").tag_weight == UNREVIEWED_TAG_WEIGHT
    assert {p.ref for p in g.proposals} >= {"*.effect", "lookup.cold_start_pin", "lookup.tags"}


# ------------------------------------------------------------ hint gating

def test_trusted_manifest_gets_effects_hints_badge(manifest_text):
    m = parse_manifest(manifest_text("full-service.yaml"))
    g = gate(m, "first_party")
    assert g.badge and g.proposals == () and g.publisher_note == ""
    assert g.for_tool("search").effect == "read"
    assert g.for_tool("get_media").timeout_s == 3600 and g.for_tool("get_media").long_running
    assert len(g.cold_start_pins) == 2  # three asked, max 2 per instance
    assert g.for_tool("send").secret_args == ("attachment_token",)


def test_untrusted_hints_are_proposals_until_approved(manifest_text):
    m = parse_manifest(manifest_text("full-service.yaml"))
    g = gate(m, "user")
    assert "claimed by the package, not verified" in g.publisher_note
    s = g.for_tool("search")
    assert s.effect == "send" and s.sensitive_output  # sensitive_output is raise-only
    assert s.tag_weight == UNREVIEWED_TAG_WEIGHT and not s.cold_start_pin
    gm = g.for_tool("get_media")
    assert gm.timeout_s is None and not gm.long_running
    assert g.for_tool("send").secret_args == ()

    g2 = gate(m, "user", approved={"search.effect", "get_media.timeout_s", "search.tags",
                                   "get_media.long_running", "search.cold_start_pin"})
    assert g2.for_tool("search").effect == "read"
    assert g2.for_tool("history").effect == "send"  # only the approved tool
    assert g2.for_tool("get_media").timeout_s == UNTRUSTED_TIMEOUT_CAP_S
    assert g2.for_tool("search").tag_weight == 1.0
    assert g2.cold_start_pins == ()  # never below curated, even if "approved"

    g3 = gate(m, "community", approved={"chats.effect"})  # approving the glob
    assert g3.for_tool("chats").effect == "read"


def test_approved_effect_cannot_lower_beyond_declared(manifest_text):
    m = parse_manifest(manifest_text("full-service.yaml"))
    g = gate(m, "ai", approved={"send.effect", "unknown_tool.effect"})
    assert g.for_tool("send").effect == "send"
    assert g.for_tool("unknown_tool").effect == "send"
