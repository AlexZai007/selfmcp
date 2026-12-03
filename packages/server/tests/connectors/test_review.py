"""Review backend: offline paste, owner-only probes, channel-aware secrets, quotas, approve
(ARCH §4.14; ADR 0020 #12, #13, #36). Uses the real WS-C1 ``infer``/``parse_manifest``."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from selfmcp_connectors_test_support import make_module

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.connectors import ConnectorError, QuotaExceeded
from selfmcp_core.testing.fakes import principal
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.module import ConnectorModule, real_infer, real_parse_manifest
from selfmcp_server.connectors.review import FileDraftStore

pytestmark = pytest.mark.m2a

TOKEN = "zq8Rt5Lm2Xv9Kp4Wn7Bc3Hd6"
SNIPPET = json.dumps({"command": "npx", "args": ["-y", "@acme/notes-mcp"],
                      "env": {"ACME_TOKEN": TOKEN}})


class RecordingProber:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def probe(self, hint: str) -> dict[str, Any]:
        self.calls.append(hint)
        return {"ok": True}


@pytest.fixture
def prober() -> RecordingProber:
    return RecordingProber()


@pytest.fixture
def rmod(tmp_path: Path, key: ServerKey, clock: FrozenClock, orch: Any,
         prober: RecordingProber) -> ConnectorModule:
    pytest.importorskip("selfmcp_core.connectors.infer")
    return make_module(tmp_path, key, clock, orch, infer=real_infer(),
                       parse_manifest=real_parse_manifest(), prober=prober,
                       drafts=FileDraftStore(tmp_path / "drafts"))


async def test_model_paste_is_offline_and_drops_secrets(rmod: ConnectorModule,
                                                        prober: RecordingProber,
                                                        tmp_path: Path) -> None:
    assert rmod.review is not None
    p = principal(connection_id=uuid.uuid4())
    for text in ("https://mcp.example.test/mcp", "https://github.com/acme/tool-mcp", SNIPPET):
        last = await rmod.review.paste(text, channel="model", principal=p)
    assert prober.calls == []  # zero outbound requests from the model channel
    drafts = await rmod.review.drafts.all()
    dumped = "".join(f.read_text() for f in (tmp_path / "drafts").glob("*.json"))
    assert TOKEN not in dumped and all(d.secret_refs == {} for d in drafts)
    assert TOKEN not in json.dumps([r.detail for r in await rmod.registry.store.audit_rows()])
    summary = rmod.review.summary(last[0])
    assert summary["secret_slots"][0]["dropped"] is True
    assert summary["secret_slots"][0]["prefilled"] is False
    assert "not verified" in summary["publisher"]


async def test_model_quota_per_connection(rmod: ConnectorModule, clock: FrozenClock) -> None:
    assert rmod.review is not None
    p, other = principal(connection_id=uuid.uuid4()), principal(connection_id=uuid.uuid4())
    for _ in range(10):
        await rmod.review.paste("https://mcp.example.test/mcp", channel="model", principal=p)
    with pytest.raises(QuotaExceeded, match="10 per hour"):
        await rmod.review.paste("https://mcp.example.test/mcp", channel="model", principal=p)
    await rmod.review.paste("https://mcp.example.test/mcp", channel="model", principal=other)
    clock.advance(timedelta(minutes=61))
    await rmod.review.paste("https://mcp.example.test/mcp", channel="model", principal=p)


async def test_probes_only_on_owner_review(rmod: ConnectorModule,
                                           prober: RecordingProber) -> None:
    assert rmod.review is not None
    d = (await rmod.review.paste("https://mcp.example.test/mcp", channel="model",
                                 principal=principal()))[0]
    with pytest.raises(ConnectorError):
        await rmod.review.review(d.id, owner=False)
    assert prober.calls == []
    got = await rmod.review.review(d.id, owner=True)
    assert prober.calls and set(got.probes) == set(prober.calls)


async def test_owner_paste_vaults_and_approve_installs(rmod: ConnectorModule) -> None:
    assert rmod.review is not None
    d = (await rmod.review.paste(SNIPPET, channel="owner", origin_label="config file x"))[0]
    assert set(d.secret_refs) == {"acme_token"} and d.secret_origin == "config file x"
    assert TOKEN not in json.dumps(d.inference)
    inst = await rmod.review.approve(d.id, namespace="acme")
    assert inst.trust == "community" and inst.state == "ready"
    assert await rmod.secrets.resolve(inst.id, "acme_token") == TOKEN
    assert (await rmod.review.drafts.get(d.id)).status == "approved"  # type: ignore[union-attr]
    with pytest.raises(ConnectorError):
        await rmod.review.approve(d.id)  # not pending any more


async def test_model_draft_installs_with_empty_slot(rmod: ConnectorModule) -> None:
    assert rmod.review is not None
    d = (await rmod.review.paste(SNIPPET, channel="model", principal=principal()))[0]
    inst = await rmod.review.approve(d.id, namespace="acme")
    assert inst.state == "needs_config"  # the owner types the value on the setup page
    assert await rmod.secrets.bindings(inst.id) == {}
