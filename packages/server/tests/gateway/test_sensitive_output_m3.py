"""``sensitive_output`` end to end (PLAN M3 WS-Gateway, ARCH §4.10): manifest hint ->
connector provider -> real catalog store -> scope gate and session taint in the dispatcher.

Nothing sets the flag on a catalog entry by hand here: the mail-shaped manifest declares
it, and the rest of the stack has to carry it.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts import ToolResult
from selfmcp_core.contracts.approvals import ApprovalTarget, ApprovalToken
from selfmcp_core.contracts.tools import ToolDef
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import StaticToolProvider, call_context, principal, tool_def
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.catalog.core import RELEASE_ACTION, release_target
from selfmcp_server.catalog.defhash import def_hash
from selfmcp_server.catalog.memory import MemoryCatalogStore
from selfmcp_server.connectors.provider import ConnectorInstanceProvider

pytestmark = [pytest.mark.m3]

READ_ONLY = frozenset({"notes:read", "tools:read"})
MAIL = dict(effects={"read": ["search", "read", "labels"], "send": ["send"]},
            tool_hints={"search": {"sensitive_output": True},
                        "read": {"sensitive_output": True}})


def _connectors_support() -> Any:
    name = "selfmcp_connectors_test_support"
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[1] / "connectors" / "support.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


class Inner:
    """The transport under a connector instance: plain tools, no hints of its own."""

    id, namespace, kind = "inner", "mail", "connector"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_tools(self) -> list[ToolDef]:
        return [ToolDef(n, f"{n} mail", {"type": "object", "properties": {}})
                for n in ("search", "read", "labels", "send")]

    async def call(self, name: str, args: dict[str, Any], ctx: Any) -> ToolResult:
        self.calls.append(name)
        return ToolResult.text(f"{name}: a private letter")

    def on_tools_changed(self, cb: Any) -> None: ...


async def _mail(tmp_path: Path, origin: Any) -> tuple[ConnectorInstanceProvider, Inner]:
    cs = _connectors_support()
    mod = cs.make_module(tmp_path, ServerKey(tmp_path / "server.key"), FrozenClock(),
                         cs.FakeOrchestrator())
    inst = await mod.registry.install(cs.manifest("mail", **MAIL), origin=origin)
    if inst.state != "ready":
        inst = await mod.registry.set_state(inst.id, "ready")
    conn = await mod.registry.connector("mail")
    inner = Inner()
    return ConnectorInstanceProvider(mod.registry, inst, conn, inner,
                                     base_url="https://hub.example.test"), inner


@pytest.mark.parametrize("origin", ["IMAGE", "PASTE"])
async def test_manifest_hint_reaches_the_tool_definition(tmp_path: Path, origin: str) -> None:
    """Raise-only: honoured for a first-party connector and for an unreviewed one."""
    prov, _ = await _mail(tmp_path, getattr(_connectors_support(), origin))
    tools = {t.name: t for t in await prov.list_tools()}
    assert tools["search"].sensitive_output and tools["read"].sensitive_output
    assert not tools["labels"].sensitive_output and not tools["send"].sensitive_output


async def test_catalog_keeps_the_hint_and_never_lowers_it() -> None:
    store = MemoryCatalogStore()
    plain = tool_def("read", "Read a letter")
    marked = tool_def("read", "Read a letter", sensitive_output=True)
    assert def_hash(plain) != def_hash(marked)  # a definition change either way
    await store.sync_upstream("u_mail", "mail", [marked])
    entry = await store.get("mail__read")
    assert entry is not None and entry.sensitive_output
    diff = await store.sync_upstream("u_mail", "mail", [plain])  # the upstream drops it
    assert diff.changed == ["mail__read"]
    # a changed definition is held for the owner (M4 pinning); the hint stays raised on
    # the held row and after the release
    [held] = await store.held()
    assert held.status == "changed" and held.sensitive_output
    target = release_target("mail__read", held.def_hash)
    now = datetime.now(UTC)
    token = ApprovalToken("ch_1", RELEASE_ACTION, ApprovalTarget.of(target), "totp",
                          b"n" * 16, now, now + timedelta(minutes=5))
    assert await store.release_tool("mail__read", actor="owner", approval=token)
    assert (await store.get("mail__read")).sensitive_output  # type: ignore[union-attr]
    await store.sync_upstream("u_other", "other", [plain])
    assert not (await store.get("other__read")).sensitive_output  # type: ignore[union-attr]


async def test_mail_read_needs_msg_read_and_taints_the_session(tmp_path: Path, monkeypatch,
                                                               support) -> None:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    monkeypatch.setenv("SELFMCP_OUTBOX_SWEEP_S", "0")
    mail, inner = await _mail(tmp_path, _connectors_support().IMAGE)
    comm = StaticToolProvider("comm", [tool_def("fetch", effect="read")], kind="connector")
    comm.trust, comm.egress = "community", "public"  # type: ignore[attr-defined]

    def providers(ctx: Any) -> None:
        ctx.add_provider_source(lambda: [mail, comm])

    settings = Settings(env="test", use_fakes=False, data_dir=tmp_path / "data",
                        log_json=False)
    h = support.Harness(settings, extra=[providers],
                        services={"catalog": MemoryCatalogStore()})
    async with h:
        for prov in (mail, comm):
            await h.registry.sync(prov.id)
        entry = await h.services.catalog.get("mail__read")
        assert entry is not None and entry.sensitive_output and entry.effect == "read"

        reader = principal(scopes=READ_ONLY)
        out = await h.dispatcher.dispatch("mail__read", {}, call_context(reader))
        assert out.status == "denied"
        err = out.result.structured["error"]
        assert err["code"] == "insufficient_scope" and err["missing_scopes"] == ["msg:read"]
        assert inner.calls == []
        out = await h.dispatcher.dispatch("mail__labels", {}, call_context(reader))
        assert out.status == "ok"  # a plain read of the same connector is still allowed
        out = await h.dispatcher.dispatch("comm__fetch", {}, call_context(reader))
        assert out.status == "ok"

        me = principal()
        out = await h.dispatcher.dispatch("mail__read", {}, call_context(me))
        assert out.status == "ok" and out.tainted
        tracker = h.dispatcher.deps.taint()
        assert await tracker.tainted(me.connection_id) == "sensitive_output"
        assert h.services.taint is tracker  # the slot the panel reads
        out = await h.dispatcher.dispatch("comm__fetch", {"q": "x"}, call_context(me))
        assert out.status == "pending_confirmation" and out.draft_id
        assert comm.calls == [("fetch", {})]  # only the read-only connection's call ran
        draft = await h.services.outbox.get(out.draft_id)
        assert draft.tainted and draft.title == "Confirm a call to comm"
