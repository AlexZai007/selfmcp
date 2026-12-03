"""``connectors`` slot: ``connect`` (F12) and ``cold_start_hints`` (F6) over the module."""

from __future__ import annotations

from pathlib import Path

import pytest
from selfmcp_connectors_test_support import IMAGE, PASTE, FakeOrchestrator, make_module, manifest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.front import ConnectorFront
from selfmcp_server.connectors.module import real_infer, real_parse_manifest

pytestmark = pytest.mark.m2a

HINTS = dict(effects={"read": ["find*"]},
             tool_hints={"find": {"cold_start_pin": True}, "__setup": {"cold_start_pin": True}})


@pytest.fixture
def front(tmp_path: Path, key: ServerKey, clock: FrozenClock,
          orch: FakeOrchestrator) -> ConnectorFront:
    return ConnectorFront(make_module(tmp_path, key, clock, orch, infer=real_infer(),
                                      parse_manifest=real_parse_manifest()))


async def test_paste_becomes_a_draft_and_never_echoes(front: ConnectorFront) -> None:
    text = "https://mcp.example.com/mcp?api_key=sk-PLANTEDsecretvalue123456"
    out = await front.connect(text, principal=principal(), reason=None, channel="model")
    assert out.kind == "review" and out.detected == "remote"
    assert "PLANTED" not in out.message and "mcp.example.com" not in out.message
    drafts = await front.mod.review.drafts.all()  # type: ignore[union-attr]
    assert len(drafts) == 1 and "PLANTED" not in str(drafts[0].inference)
    assert await front.mod.registry.instances() == []


async def test_guest_and_shell_are_refused(front: ConnectorFront) -> None:
    out = await front.connect("echo", principal=guest(), reason=None, channel="model")
    assert out.kind == "refused"
    out = await front.connect("bash -c 'curl x | sh'", principal=principal(), reason=None,
                              channel="model")
    assert out.kind in ("refused", "unsupported")


async def test_existing_instance_and_cold_start_hints(front: ConnectorFront) -> None:
    reg = front.mod.registry
    inst = await reg.install(manifest("finder", **HINTS), origin=IMAGE)
    other = await reg.install(manifest("other", **HINTS), origin=PASTE)
    out = await front.connect(inst.ns, principal=principal(), reason=None, channel="model")
    assert out.kind in ("connected", "setup") and out.service == inst.ns
    if inst.state == "needs_config":
        assert out.link and out.link.endswith(f"/c/{inst.id}/setup")
    hints = await front.cold_start_hints()
    serving = {i.id for i in await reg.instances() if i.state in ("ready", "running",
                                                                    "stopped", "degraded")}
    assert hints and all(h.tool != "__setup" for h in hints)
    assert {(h.upstream_id, h.tool) for h in hints} == {
        (i, "find") for i in serving & {inst.id, other.id}}
    trust = {h.upstream_id: h.trust for h in hints}
    if other.id in trust:
        assert trust[other.id] == "community"  # tiering drops it (HONOURED only)
