"""The whole install through the daemon against the real ``/setup/api`` routes of a
SelfMCP app in this process (ADR 0071): real owner setup with a setup token, real
sign-in with the owner password and authenticator codes, every installer call through
``HttpInstallerApi``. Behind the routes the app runs on fakes (memory auth store, fake
vault, git notes in a temporary folder); ``make e2e-install`` runs the same flow against
the provisioned fake VPS with Postgres and vaultd."""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parent))
from real_server import RealServerWorld, now

from selfmcp_core.settings import Settings
from selfmcp_core.testing.m3_fakes import FakeVault
from selfmcp_installer.clients import configs as C
from selfmcp_installer.contracts.state import dump_state

# The server half of this test is the real SelfMCP app, a Linux-only component (it runs in
# Docker on the VPS and uses POSIX file modes and fchmod). On a Windows host only that half
# cannot run; the installer half on both OS layouts is covered there by test_whole_install.py.
pytestmark = [pytest.mark.m5, pytest.mark.fixtures,
              pytest.mark.skipif(os.name == "nt", reason="runs the Linux-only server in "
                                 "process; installer side covered by test_whole_install.py")]

OSES = [o for o in ("macos", "windows") if os.environ.get("FIXTURE", o) == o]
URL = "http://127.0.0.1:8765/mcp"


class Vault24(FakeVault):
    async def init(self, password: str) -> str:
        await super().init(password)
        self.state.recovery = " ".join(f"w{secrets.token_hex(2)}" for _ in range(24))
        return self.state.recovery


@pytest.fixture
def server(tmp_path: Path) -> Any:
    from selfmcp_server.app import create_app
    from selfmcp_server.setup_api import get_service

    settings = Settings(env="test", use_fakes=True, data_dir=tmp_path / "data",
                        log_json=False, public_url="http://127.0.0.1:8765")
    app = create_app(settings)
    with TestClient(app):
        svc = get_service(app.state.ctx)
        svc.deps.refresh()
        svc.deps.vault = Vault24()
        yield SimpleNamespace(app=app, svc=svc)


@pytest.mark.parametrize("os_name", OSES)
async def test_whole_install_against_the_real_routes(tmp_path: Path, os_name: str,
                                                     server: Any) -> None:
    svc = server.svc

    async def setup_token() -> SecretStr:
        return SecretStr(svc.tokens.issue())

    def http() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), timeout=60)

    async def call(tok: Any, client: str) -> None:  # the client's `status` call, logged
        svc.deps.calllog.records.append(SimpleNamespace(
            client_connection_id=tok.connection_id, ts=now(), tool="status"))

    w = RealServerWorld(os_name, tmp_path, url=URL, setup_token=setup_token,
                        http_client=http, call=call)
    out = await w.run()
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                      if r.status != "done"}
    exp = w.fx.expected
    st = svc.store.load()

    # owner, vault, authenticator and backup choice live on the server
    owner = await svc.deps.auth.store.get_owner()
    assert owner is not None and st["totp_confirmed"] and st["backup"]["kind"] == "s3"
    assert (await svc.deps.vault.status()).state == "unlocked"

    # one device, registered by this installer, with the expected facts
    devices = await svc.deps.registry.list("owner")
    assert [d.name for d in devices] == ["test-computer"]
    dev = devices[0]
    assert out.upload is not None and out.upload.device_id == dev.id
    for k, v in exp["device_facts"].items():
        got = sorted(dev.values(k))  # type: ignore[arg-type]
        assert got == (sorted(v) if isinstance(v, list) else [v]), k

    # every connection the installer made is bound to it
    conns = [c for c in await svc.deps.auth.store.list_connections()]
    assert conns and all(c.device_id == dev.id for c in conns)

    # MCPs moved through the connect path (ADR 0103): one draft each, installed at once,
    # values held by the server's secret store, never in a draft
    drafts = await svc.deps.connectors.review.drafts.all()
    assert len(drafts) == len(exp["drafts"])
    for d in drafts:
        assert d.channel == "owner" and d.status == "approved", (d.id, d.status)
        blob = json.dumps(d.inference) + json.dumps(d.files)
        assert not [p for p in exp["planted"] if w.fx.values[p["id"]] in blob]
    docs = next(d for d in drafts if (d.manifest or {}).get("id") == "docs-remote")
    assert len(docs.secret_refs) == 2  # the URL key and the Authorization header

    # uploads: the server holds exactly what was sent; planted values never in a file
    manifest = svc.store.load()["uploads"]
    assert out.upload.files == len(manifest)
    notes = svc.deps.notes.root
    text = "\n".join(p.read_text("utf-8", "replace") for p in notes.rglob("*")
                     if p.is_file() and ".git" not in p.parts)
    if svc.deps.skills_root is not None and svc.deps.skills_root.is_dir():
        text += "\n".join(p.read_text("utf-8", "replace")
                          for p in svc.deps.skills_root.rglob("*") if p.is_file())
    for p in exp["planted"]:
        value = w.fx.values[p["id"]]
        if p["expect"] in ("detect", "excluded"):
            assert value not in text, p["id"]
    verify = out.phases["verify"].detail
    assert verify["manifest_ok"] is True and verify["restic_verified"] is False

    # clients: every client but claude.ai (needs a real account) verified a real call
    for c in out.clients:
        if c.client == "claude_desktop":
            assert not c.verified
        else:
            assert c.verified and c.self_added, c.client
    for p, data in w.mcp_json.items():
        assert p.read_bytes() == data
    names = {(e.client, e.name) for e in C.all_entries(out.os, w.fx.env)}
    for row in exp["migration"]:
        if row["scope"] != "project" and row.get("kept"):
            assert (row["client"], row["name"]) in names

    # no verified backup: nothing moved to the Trash
    assert w.trash.sent == []
    assert any(d.startswith(b"%PDF") for d in w.kit.values())
    raw = dump_state(out).decode() + w.ctx.home.log_path.read_text()[len(w.log_before):]
    for p in exp["planted"]:
        assert w.fx.values[p["id"]] not in raw, p["id"]
    server_state = svc.store.path.read_text()  # bookkeeping only: refs, paths, choices
    for p in exp["planted"]:
        assert w.fx.values[p["id"]] not in server_state, p["id"]
    if os_name == "macos":
        await _local_tools_end_to_end(server, dev, w)


async def _local_tools_end_to_end(server: Any, dev: Any, w: RealServerWorld) -> None:
    """ADR 0085 end to end on the migrated fixture: playwright with ``--browser`` and
    blender-mcp stayed on this computer; another device hears "only on test-computer" in
    ``overview`` and ``search_tools``, a call through the hub is refused, and the owner's
    "move to the server" of playwright makes a normal connector draft."""
    from selfmcp_core.testing.fakes import principal
    from selfmcp_server.devices.local_entries import LocalEntryStore, snippet
    from selfmcp_server.mcp_front.server import FrontServer

    ctx = server.app.state.ctx
    assert {"browser", "blender"} <= set(dev.values("local_mcps"))
    phone = await server.svc.deps.registry.add(principal_id="owner", name="phone",
                                               kind="account_surface", approved_by="cli")
    front = FrontServer(lambda: ctx.services)
    there = principal(device_id=phone.id)
    pv = "2026-07-28"

    ov = await front.call(there, "overview", {}, protocol_version=pv)
    text = ov.content[0]["text"]
    assert "browser — only on test-computer (not this device)" in text
    assert "blender — only on test-computer (not this device)" in text
    for query, name in (("control the browser", "browser"), ("blender scene", "blender")):
        r = await front.call(there, "search_tools", {"query": query}, protocol_version=pv)
        hit = next(t for t in r.structured["tools"] if t.get("local_only")
                   and t["name"] == name)
        assert hit["available_on"] == ["test-computer"] and hit["callable_here"] is False
    refused = await front.call(there, "browser", {}, protocol_version=pv)
    assert refused.is_error and refused.structured["error"] == "not_on_this_device"
    here = await front.call(principal(device_id=dev.id), "overview", {}, protocol_version=pv)
    assert "browser — only on" not in here.content[0]["text"]

    # what the panel's "move to the server" uses: entries without values on the server
    entries = LocalEntryStore.for_data_dir(ctx.settings.data_dir).get(dev.id)
    assert entries["blender"] == {"fixed": True}
    assert entries["browser"]["args"] == ["-y", "@playwright/mcp@latest", "--browser",
                                          "chrome"]
    stored = (ctx.settings.data_dir / "devices" / "local_mcps.json").read_text()
    for value in w.fx.values.values():
        assert value not in stored
    review = server.svc.deps.connectors.review
    (d,) = await review.paste(snippet("browser", entries["browser"]), channel="owner",
                              origin_label="device test-computer", to_server=True)
    assert d.outcome == "draft"
    assert d.manifest["source"]["identifier"] == "@playwright/mcp"
    (kept,) = await review.paste(snippet("browser", entries["browser"]), channel="owner")
    assert kept.outcome == "device_capability"  # without the owner's choice it stays
