"""Phase 8 through the server's connect path (ADR 0103): each MCP that moves is sent as
its client entry (values to the server's vault there), installed at once; resumable; an
MCP the server cannot take stays in the client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from wsmigrate_fakes import FakeHub, RecordingRunner, repo_catalog

from selfmcp_installer.clients.configs import entry_findings
from selfmcp_installer.device.hub import HubError
from selfmcp_installer.migrate.ledger import Ledger
from selfmcp_installer.migrate.plan import plan_migration
from selfmcp_installer.migrate.upload import (
    MigrationContext,
    ledger_path,
    local_files,
    migrate_and_register,
)
from selfmcp_installer.testing import FakeWizard, materialize, new_state

pytestmark = pytest.mark.m5


@pytest.fixture
def world(tmp_path: Path) -> Any:
    fx = materialize("macos", tmp_path / "fx", images=False)
    findings = list(entry_findings(fx.os, fx.env))
    plan = plan_migration(findings, repo_catalog())
    hub = FakeHub()
    state = new_state(fx.os)
    led = Ledger(ledger_path(tmp_path / ".selfmcp"), str(state.install_id))
    ctx = MigrationContext(hub, hub.login(), led, RecordingRunner())
    ui = FakeWizard(answers={"upload.device": {"name": "work-laptop"}})
    return fx, findings, plan, hub, state, ctx, ui


async def test_every_moving_mcp_is_connected_with_its_values(world: Any) -> None:
    fx, findings, plan, hub, state, ctx, ui = world
    new = await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    assert sorted(hub.drafts) == sorted(d.draft_id for d in plan.drafts)
    assert sorted(d.name for d in plan.drafts) == sorted(fx.expected["drafts"])
    assert all(d["installed"] for d in hub.drafts.values())
    assert hub.drafts["docs-remote"]["origin"] == "Claude Code (docs-remote)"
    # every value of a moved entry is in the server's vault, bound to its MCP
    values = {s.value.get_secret_value() for d in plan.drafts for s in d.secrets}
    assert values <= set(hub.vault.values())
    assert new.upload is not None and new.upload.connector_drafts == len(plan.drafts)
    # the ledger knows what landed and holds no value
    raw = ctx.ledger.path.read_text()
    assert not [v for v in values if v in raw]
    assert {r["status"] for r in ctx.ledger.connected.values()} == {"connected"}
    assert ctx.ledger.not_moved() == set()
    # a resume sends nothing again
    before = hub.calls.count("connect")
    await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    assert hub.calls.count("connect") == before


async def test_what_the_server_cannot_take_stays_in_the_client(world: Any) -> None:
    _fx, findings, plan, hub, state, ctx, ui = world
    real = hub.connect_entry

    async def picky(owner: Any, *, entry: str, files: Any = (), origin: str = "") -> Any:
        name = next(iter(json.loads(entry)["mcpServers"]))
        if name == "web-search":
            return {"status": "unsupported", "message": "no runtime"}
        if name == "fetch":
            raise HubError("your server did not answer")
        return await real(owner, entry=entry, files=files, origin=origin)

    hub.connect_entry = picky
    await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    kept = plan.keeping(ctx.ledger.not_moved())
    assert "web-search" in kept.kept("claude_code")
    assert "fetch" in kept.kept("claude_desktop")
    assert "docs-remote" not in kept.kept("claude_code")
    # Retry sends again what did not land (the server may take it now)
    hub.connect_entry = real
    await migrate_and_register(state, ui, plan=plan, findings=findings, ctx=ctx)
    assert ctx.ledger.not_moved() == set()


def test_config_files_named_in_an_entry_are_sent(tmp_path: Path) -> None:
    cfg = tmp_path / "mail.toml"
    cfg.write_text("[[accounts]]\nname = 'a'\n")
    (tmp_path / "big.json").write_text("x" * 70_000)
    body = {"command": "uvx", "args": ["mail-mcp", f"--config={cfg}", str(tmp_path)],
            "env": {"OTHER": str(tmp_path / "big.json"), "CFG": str(cfg)}}
    got = local_files(body)
    assert got == [{"path": str(cfg), "content": "[[accounts]]\nname = 'a'\n"}]
