"""M2a final review findings owned by the connector module: look-alike wording (#2), DSN
reply text (#7), curated trust through ``SourceOrigin.manifest_hash`` (#9). ADR 0031."""

from __future__ import annotations

import functools
from pathlib import Path

import pytest
from selfmcp_connectors_test_support import FakeOrchestrator, make_module, manifest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.connectors import manifest_hash, parse_manifest
from selfmcp_core.connectors.trust import ReleaseDigests, derive_trust
from selfmcp_core.contracts.connectors import ManifestRejected, SourceOrigin
from selfmcp_core.testing.fakes import principal
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors import policy
from selfmcp_server.connectors.front import ConnectorFront
from selfmcp_server.connectors.module import ConnectorModule, real_infer, real_parse_manifest
from selfmcp_server.connectors.registry import core_manifest_hash

pytestmark = [pytest.mark.m2a, pytest.mark.security]

REPO = Path(__file__).resolve().parents[4]

# ---------------------------------------------------------------- #2 homoglyphs

LOOK_ALIKES = [
    "SеlfMCP Official",            # Cyrillic e
    "ЅеlfMCP",                # Cyrillic DZE + e
    "SeIfMCP Official",                 # capital I for l
    "Se1fMCP",                          # digit 1 for l
    "SеӏƒMCP",           # Cyrillic e, palochka, f with hook
    "Ꮪelfmcp",                     # Cherokee S
    "Vаult unlock",                # Cyrillic a
    "ѵаսӏт",   # Cyrillic/Armenian only: izhitsa a u palochka te
    "rnaster password",                 # rn for m
    "ＳｅｌｆＭＣＰ",  # fullwidth (NFKC)
    "SélfMCP",                     # accent
    "hub.exampӏe.test login",      # this server's host with a look-alike
]


@pytest.mark.parametrize("text", LOOK_ALIKES)
def test_look_alike_wording_is_refused(text: str) -> None:
    with pytest.raises(policy.SetupTextRejected):
        policy.check_setup_text(text, server_hosts=("hub.example.test",))


@pytest.mark.parametrize("text", ["Mail account", "Почта: "
                                  "вход", "Café menu",
                                  "THIS SERVICE NEEDS AN API KEY", "Phone number", "Code"])
def test_ordinary_wording_still_passes(text: str) -> None:
    policy.check_setup_text(text, server_hosts=("hub.example.test",))


def test_skeleton_maps_look_alikes_to_latin() -> None:
    assert policy.skeleton("SеlfMCP") == policy.skeleton("selfmcp")
    assert policy.skeleton("SeIfMCP") == policy.skeleton("Se1fMCP") == policy.skeleton("selfmcp")
    assert policy.mixed_script_word("Sеlf") == "Sеlf"
    assert policy.mixed_script_word("Почта mail") is None


async def test_look_alike_title_falls_back_to_namespace(mod: ConnectorModule) -> None:
    inst = await mod.registry.install(manifest("echo", title="SеlfMCP Official"),
                                      origin=SourceOrigin("paste"))
    assert inst.title == "echo"


# ---------------------------------------------------------------- #7 DSN text

@pytest.fixture
def front(tmp_path: Path, key: ServerKey, clock: FrozenClock,
          orch: FakeOrchestrator) -> ConnectorFront:
    return ConnectorFront(make_module(tmp_path, key, clock, orch, infer=real_infer(),
                                      parse_manifest=real_parse_manifest()))


@pytest.mark.parametrize("dsn", [
    "postgres://app:PLANTEDpw@db.example.com:5432/app",
    "mongodb+srv://u:PLANTEDpw@cluster.example.net/db",
    "host=db.example.com user=app password=PLANTEDpw dbname=app",
    "redis://:PLANTEDpw@cache.example.com:6379/0",
])
async def test_connect_on_a_dsn_says_connection_string(front: ConnectorFront, dsn: str) -> None:
    out = await front.connect(dsn, principal=principal(), reason=None, channel="model")
    assert out.kind == "unsupported" and out.detected == "connection_string"
    assert "connection string" in out.message
    assert "owner's computer" not in out.message and "shell command" not in out.message
    assert "PLANTED" not in out.message and "example" not in out.message
    drafts = await front.mod.review.drafts.all()  # type: ignore[union-attr]
    assert all("PLANTED" not in str(d.inference) for d in drafts)


# ---------------------------------------------------------------- #9 curated trust

CAT = "/app/catalog/connectors/weather.yaml"
PIN = "sha256:" + "b" * 64


def _weather() -> object:
    return manifest("weather", effects={"read": ["forecast"]})


async def test_curated_trust_reachable_with_core_manifest_hash(mod: ConnectorModule) -> None:
    m = _weather()
    release = ReleaseDigests(catalog={"weather": PIN},
                             catalog_manifests={"weather": core_manifest_hash(m.to_json())})
    mod.registry._derive_trust = functools.partial(derive_trust, release=release)  # type: ignore[attr-defined]
    inst = await mod.registry.install(m, origin=SourceOrigin("catalog", path=CAT, digest=PIN))
    assert inst.trust == "curated"


async def test_caller_supplied_manifest_hash_is_ignored(mod: ConnectorModule) -> None:
    shipped = _weather()
    release = ReleaseDigests(catalog={"weather": PIN},
                             catalog_manifests={"weather": core_manifest_hash(shipped.to_json())})
    mod.registry._derive_trust = functools.partial(derive_trust, release=release)  # type: ignore[attr-defined]
    widened = manifest("weather", effects={"read": ["forecast", "send_all"]})
    origin = SourceOrigin("catalog", path=CAT, digest=PIN,
                          manifest_hash=core_manifest_hash(shipped.to_json()))  # a lie
    inst = await mod.registry.install(widened, origin=origin)
    assert inst.trust == "community"


def test_registry_hash_equals_core_manifest_hash() -> None:
    m = parse_manifest((REPO / "connectors/mail/selfmcp.connector.yaml").read_text())
    assert core_manifest_hash(m.to_json()) == manifest_hash(m)


@pytest.mark.parametrize("key", ["x-selfmcp-trust", "x_first_party", "_verified",
                                 "x-official-badge"])
async def test_vendor_extension_trust_keys_rejected(mod: ConnectorModule, key: str) -> None:
    with pytest.raises(ManifestRejected):
        await mod.registry.install(manifest("claims", **{key: True}),
                                   origin=SourceOrigin("paste"))
