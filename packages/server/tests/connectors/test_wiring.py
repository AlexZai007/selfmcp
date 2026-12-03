"""``register(ctx)``: module wiring, setup route, CLI group, ``events_recent`` provider."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from selfmcp_core.settings import Settings
from selfmcp_server.app import build_context, create_app

pytestmark = pytest.mark.m2a

MODULES = ["selfmcp_server.auth", "selfmcp_server.connectors"]


def test_register_wires_everything(settings: Settings) -> None:
    from selfmcp_server.connectors import get_module

    ctx = build_context(settings, modules=MODULES)
    mod = get_module(ctx)
    assert mod.review is not None  # WS-C1 inference available
    assert any(p.id == "builtin_events" for p in ctx.services.builtin_providers)
    assert any(name == "connector" for _, name in ctx.cli_groups)
    app = create_app(settings, modules=MODULES)
    with TestClient(app) as c:
        r = c.get("/c/u_missing/setup")
        assert r.status_code == 404 and "Unknown connector" in r.text


def test_cli_paste_and_list(settings: Settings) -> None:
    ctx = build_context(settings, modules=MODULES)
    cli = next(app for app, name in ctx.cli_groups if name == "connector")
    runner = CliRunner()
    r = runner.invoke(cli, ["paste", "https://mcp.example.test/mcp"])
    assert r.exit_code == 0, r.output
    assert '"source": "remote"' in r.output
    r = runner.invoke(cli, ["list"])
    assert r.exit_code == 0 and r.output.strip() == "[]"
