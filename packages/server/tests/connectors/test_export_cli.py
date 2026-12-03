"""``selfmcp connector export <id> --server-json`` (PLAN M2b WS-Export, ADR 0037)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from selfmcp_core.connectors import from_server_json, parse_manifest
from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_server.connectors.cli import build_connector_cli
from selfmcp_server.connectors.module import ConnectorModule

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]

SAMPLES = Path(__file__).resolve().parents[4] / "tests/fixtures/connectors/serverjson"


def _cli(mod: ConnectorModule) -> Any:
    @asynccontextmanager
    async def source() -> Any:
        yield mod
    return build_connector_cli(source)


async def _install(mod: ConnectorModule, manifest: Any) -> None:
    await mod.registry.install(manifest, origin=SourceOrigin(kind="paste", channel="owner"),
                               config={"city": "Springfield", "host": "db.example.com"})


def _run(mod: ConnectorModule, *args: str) -> Any:
    return CliRunner().invoke(_cli(mod), ["export", *args])


async def test_export_prints_a_server_json_that_imports_back(mod: ConnectorModule) -> None:
    sample = json.loads((SAMPLES / "npm-basic.json").read_text(encoding="utf-8"))
    manifest = from_server_json(sample).manifest
    assert manifest is not None
    await _install(mod, manifest)
    r = await asyncio.to_thread(_run, mod, "weather", "--server-json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["name"] == "io.github.example/weather"
    assert doc["packages"][0]["identifier"] == "@example/weather-mcp"
    assert from_server_json(doc).manifest == manifest  # lossless
    assert "Springfield" not in r.stdout  # instance config values are not part of it
    assert "_review" not in r.stdout
    assert r.stderr == ""


async def test_export_to_file_and_lossy_fields(mod: ConnectorModule, tmp_path: Path) -> None:
    manifest = parse_manifest({
        "schema": "selfmcp.connector/v1", "id": "demo", "title": "Demo",
        "description": "A demo connector.", "version": "1.0.0", "account_kind": "mailbox",
        "source": {"kind": "pypi", "identifier": "example-demo", "version": "1.0.0"},
        "effects": {"read": ["search"]}})
    await _install(mod, manifest)
    r = await asyncio.to_thread(_run, mod, "demo", "--server-json")
    assert r.exit_code == 1 and "namespace" in r.stderr and r.stdout == ""
    out = tmp_path / "server.json"
    r = await asyncio.to_thread(_run, mod, "demo", "--server-json", "--namespace",
                                "io.github.example", "--out", str(out))
    assert r.exit_code == 0, r.output
    assert "account_kind" in r.stderr and r.stdout == ""
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["name"] == "io.github.example/demo"
    pub = doc["_meta"]["io.modelcontextprotocol.registry/publisher-provided"]
    assert pub["io.github.example.selfmcp/connector"] == {
        "effects": {"read": ["search"], "write": [], "send": []}}
    r = await asyncio.to_thread(_run, mod, "demo", "--server-json", "--namespace",
                                "io.github.example", "--strict")
    assert r.exit_code == 1 and "not lossless" in r.stderr


async def test_export_errors(mod: ConnectorModule) -> None:
    r = await asyncio.to_thread(_run, mod, "missing", "--server-json")
    assert r.exit_code == 1 and "no connector" in r.stderr
    r = await asyncio.to_thread(_run, mod, "missing")
    assert r.exit_code == 2  # a format must be chosen
    manifest = parse_manifest({
        "schema": "selfmcp.connector/v1", "id": "local-demo", "title": "Local",
        "description": "A local connector.", "version": "1.0.0",
        "registry_name": "io.github.example/local-demo",
        "source": {"kind": "local", "path": "connectors/local-demo", "sha256": "a" * 64}})
    await _install(mod, manifest)
    r = await asyncio.to_thread(_run, mod, "local-demo", "--server-json")
    assert r.exit_code == 1 and "unsupported" in r.stderr and r.stdout == ""
