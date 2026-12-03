"""``register(ctx)`` of the scaffold module: provider, push route, CLI commands in the
``connector`` group, dev-profile review approval (ADR 0057)."""

from __future__ import annotations

import json
import shutil

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from selfmcp_core.settings import Settings
from selfmcp_server.app import build_context, create_app

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]

if shutil.which("git") is None:
    pytest.skip("git is not installed", allow_module_level=True)

MODULES = ["selfmcp_server.auth", "selfmcp_server.connectors",
           "selfmcp_server.connectors.scaffold"]


def test_register_wires_provider_route_and_cli(settings: Settings) -> None:
    from selfmcp_server.connectors.scaffold import get

    ctx = build_context(settings, modules=MODULES)
    m = get(ctx)
    assert m is not None and m.allow_cli  # test profile: factor-free CLI approvals
    assert any(p.id == "builtin_connectors_scaffold" for p in ctx.services.builtin_providers)
    cli = next(app for app, name in ctx.cli_groups if name == "connector")
    names = {c.name for c in cli.registered_commands}
    assert {"push", "scaffold-list", "scaffold-reviews", "scaffold-approve",
            "registry-allow", "registry-list", "registry-revoke", "build"} <= names
    app = create_app(settings, modules=MODULES)
    with TestClient(app) as c:
        r = c.post("/api/connectors/push", content=b"x")
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_cli_lists_projects_and_registries(settings: Settings) -> None:
    ctx = build_context(settings, modules=MODULES)
    cli = next(app for app, name in ctx.cli_groups if name == "connector")
    runner = CliRunner()
    r = runner.invoke(cli, ["registry-allow", "quay.example.net"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == ["quay.example.net"]
    r = runner.invoke(cli, ["registry-allow", "ghcr.io"])
    assert r.exit_code == 1 and "bad_host" in r.output
    r = runner.invoke(cli, ["scaffold-reviews"])
    assert r.exit_code == 0 and json.loads(r.output) == []


def test_disabled_by_setting(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_server.connectors.scaffold import get

    monkeypatch.setenv("SELFMCP_SCAFFOLD_ENABLED", "false")
    ctx = build_context(settings, modules=MODULES)
    assert get(ctx) is None
    assert not any(p.id == "builtin_connectors_scaffold"
                   for p in ctx.services.builtin_providers)
