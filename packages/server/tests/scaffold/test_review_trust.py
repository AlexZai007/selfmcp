"""Install reviews against the real connector registry (ADR 0057 review fixes): AI code
never reaches the trust of an installed curated/user connector, a push never lands on a
curated id, and approving a review does not accept the AI's declared effects."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from selfmcp_core.clock import FrozenClock
from selfmcp_core.connectors.manifest import parse_manifest
from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_core.contracts.scaffold import ScaffoldRefused
from selfmcp_core.testing.connector_fakes import fake_trust
from selfmcp_core.testing.m4_fakes import FakeSandbox
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.module import build_module, memory_stores, real_parse_manifest
from selfmcp_server.connectors.review import MemoryDraftStore
from selfmcp_server.connectors.scaffold import (
    MemoryScaffoldStore,
    ScaffoldManager,
    ScaffoldSettings,
    curated_ids,
    default_templates,
    registry_installer,
    taken_ids,
)
from selfmcp_server.connectors.scaffold.push import pack_folder

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]

if shutil.which("git") is None:
    pytest.skip("git is not installed", allow_module_level=True)

TEMPLATE = Path(__file__).resolve().parents[4] / "connectors" / "_templates" / "python"


def _manifest(cid: str, **source: str) -> dict:
    m = yaml.safe_load((TEMPLATE / "selfmcp.connector.yaml").read_text())
    m["id"] = cid
    m["source"] = source or {"kind": "npm", "identifier": f"@example/{cid}",
                             "version": "1.0.0"}
    return m


@pytest.fixture
def bed(tmp_path: Path):
    clock = FrozenClock()
    store, events = memory_stores()
    key = ServerKey(tmp_path / "server.key")
    mod = build_module(store=store, event_store=events, cipher=key, signer=key,
                       secrets_file=tmp_path / "connectors" / "secrets.bin",
                       base_url="https://hub.example.test", derive_trust=fake_trust,
                       drafts=MemoryDraftStore(), orchestrator=None,
                       parse_manifest=real_parse_manifest(),
                       server_hosts=("hub.example.test",), clock=clock)

    def manager(*, guard: bool) -> ScaffoldManager:
        return ScaffoldManager(
            root=tmp_path / "user", sources_dir=tmp_path / "sources",
            reviews_dir=tmp_path / "reviews", templates=default_templates(ScaffoldSettings()),
            store=MemoryScaffoldStore(), sandbox=FakeSandbox(), clock=clock,
            installer=registry_installer(mod), allow_unverified_approve=True,
            taken=taken_ids(mod, tmp_path / "catalog") if guard else None)

    return mod, manager


async def _install(mod, cid: str, origin_kind: str, **source: str) -> None:
    origin = SourceOrigin(kind=origin_kind, path=f"/app/catalog/connectors/{cid}.yaml",  # type: ignore[arg-type]
                          digest="sha256:" + "a" * 64)
    await mod.registry.install(parse_manifest(_manifest(cid, **source)), origin=origin)


async def test_scaffold_refuses_installed_and_curated_ids(bed, tmp_path):
    mod, manager = bed
    await _install(mod, "github", "catalog")
    (tmp_path / "catalog" / "connectors").mkdir(parents=True)
    (tmp_path / "catalog" / "connectors" / "memory.yaml").write_text("id: memory\n")
    (tmp_path / "catalog" / "connectors" / "memory.catalog.yaml").write_text("x: 1\n")
    assert curated_ids(tmp_path / "catalog") == {"memory"}
    mgr = manager(guard=True)
    for name in ("github", "memory"):
        with pytest.raises(ScaffoldRefused, match="exists"):
            await mgr.scaffold(name, "python", "p", principal_id="owner", connection_id=None)


@pytest.mark.parametrize("kind", ["catalog", "upload"])
async def test_ai_review_onto_a_curated_or_user_connector_is_refused(bed, kind):
    mod, manager = bed
    await _install(mod, "gh-tool", kind,
                   **({"kind": "local", "path": "x"} if kind == "upload" else {}))
    before = await mod.registry.connector("gh-tool")
    mgr = manager(guard=False)  # even past the scaffold-time check
    await mgr.scaffold("gh-tool", "python", "p", principal_id="owner", connection_id=None)
    rid = await mgr.install("gh-tool", principal_id="owner", connection_id=None)
    with pytest.raises(ScaffoldRefused, match="exists"):
        await mgr.approve(rid)
    after = await mod.registry.connector("gh-tool")
    assert after == before and not await mod.registry.store.updates(connector_id="gh-tool")
    assert mgr.review(rid).status == "pending"


async def test_push_onto_a_curated_id_is_refused(bed, tmp_path):
    mod, manager = bed
    await _install(mod, "cur-tool", "catalog")
    d = tmp_path / "push-src"
    d.mkdir()
    (d / "selfmcp.connector.yaml").write_text(yaml.safe_dump(
        _manifest("cur-tool", kind="local", path="x", build="python")))
    mgr = manager(guard=True)
    rid = await mgr.push(pack_folder(d), principal_id="owner")
    with pytest.raises(ScaffoldRefused, match="exists"):
        await mgr.approve(rid)
    assert (await mod.registry.connector("cur-tool")).trust == "curated"


async def test_ai_connector_stays_ai_and_its_effects_stay_send(bed):
    mod, manager = bed
    mgr = manager(guard=True)
    await mgr.scaffold("ai-tool", "python", "p", principal_id="owner", connection_id=None)
    rid = await mgr.install("ai-tool", principal_id="owner", connection_id=None)
    done = await mgr.approve(rid)
    assert done.status == "installed" and done.result["trust"] == "ai"
    assert not done.accept_effects
    # the template declares `read: [hello]`; without the owner's choice it stays `send`
    assert await mod.registry.effective_effects("ai-tool") == {}
    # an update of an ai connector by an ai review is a proposal and keeps trust `ai`
    await mgr.write_file("ai-tool", "src/ai_tool_connector/extra.py", "X = 1\n",
                         principal_id="owner")
    rid2 = await mgr.install("ai-tool", principal_id="owner", connection_id=None)
    prop = await mgr.approve(rid2)
    assert prop.status == "proposed"
    import uuid

    await mod.registry.decide_update(uuid.UUID(prop.result["update_id"]), approve=True)
    conn = await mod.registry.connector("ai-tool")
    assert conn.trust == "ai" and conn.source_kind == "local"
    assert await mod.registry.effective_effects("ai-tool") == {}


async def test_owner_can_accept_declared_effects_explicitly(bed):
    mod, manager = bed
    mgr = manager(guard=True)
    await mgr.scaffold("ai-ok", "python", "p", principal_id="owner", connection_id=None)
    rid = await mgr.install("ai-ok", principal_id="owner", connection_id=None)
    done = await mgr.approve(rid, accept_effects=True)
    assert done.accept_effects and mgr.review(rid).summary()["accept_effects"] is True
    assert (await mod.registry.effective_effects("ai-ok"))["read"] == ["hello"]
