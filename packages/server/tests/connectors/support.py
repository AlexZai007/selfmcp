"""Helpers for WS-C3 tests (conftest loads this as ``selfmcp_connectors_test_support``).

Dict-backed manifests, a fake orchestrator that runs
WS-C4 fixture servers in-process, and a memory-backed ``ConnectorModule``."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_core.contracts.types import RunMode, Trust
from selfmcp_core.testing.connector_fakes import fake_trust
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.module import ConnectorModule, build_module, memory_stores
from selfmcp_server.connectors.review import MemoryDraftStore

REPO = Path(__file__).resolve().parents[4]
FIXTURES = REPO / "connectors" / "_fixtures"


class DictManifest:
    """Satisfies ``ConnectorManifest`` structurally over a plain manifest dict."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self._d = dict(data)
        d = self._d
        self.id = d["id"]
        self.title = d.get("title", d["id"])
        self.description = d.get("description", "")
        self.version = d.get("version", "0.1.0")
        self.instances = d.get("instances", "single")
        self.source = SimpleNamespace(kind=(d.get("source") or {}).get("kind", "local"))
        self.transport = d.get("transport", "stdio")
        self.secrets = [SimpleNamespace(name=s["name"], required=s.get("required", True),
                                        output=s.get("output", False))
                        for s in d.get("secrets") or []]
        self.auth = [SimpleNamespace(kind=a.get("kind", "none")) for a in d.get("auth") or []]
        self.run = SimpleNamespace(mode=(d.get("run") or {}).get("mode", "on_demand"))
        self.network = SimpleNamespace(egress=(d.get("network") or {}).get("egress", "none"))
        self.events = [SimpleNamespace(type=e["type"], sensitive=e.get("sensitive", False))
                       for e in d.get("events") or []]
        self.provides = d.get("provides") or []
        self.help_hosts = d.get("help_hosts") or []
        self.placement = d.get("placement", "server")

    def to_json(self) -> dict[str, Any]:
        return dict(self._d)


def manifest(id: str, **kw: Any) -> DictManifest:
    return DictManifest({"schema": "selfmcp.connector/v1", "id": id, "title": id.title(),
                         "source": {"kind": "local"}, **kw})


def load_yaml_manifest(fixture_dir: str) -> DictManifest:
    import yaml

    return DictManifest(yaml.safe_load((FIXTURES / fixture_dir / "selfmcp.connector.yaml")
                                       .read_text()))


def fixture_module(fixture_dir: str, module: str) -> Any:
    src = FIXTURES / fixture_dir / "src"
    if not src.exists():
        pytest.skip(f"fixture {fixture_dir} not present (WS-C4)")
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    return importlib.import_module(module)


@dataclass
class FakeOrchestrator:
    """WS-C2 orchestrator stand-in. ``servers`` maps instance id -> in-process MCPServer."""

    digest: str = "sha256:" + "a" * 64
    servers: dict[str, Any] = field(default_factory=dict)
    started: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    trashed: list[str] = field(default_factory=list)
    fail_trash: bool = False
    fail_install: bool = False
    calls: list[tuple[str, str]] = field(default_factory=list)

    async def install(self, instance_id: str, manifest: Mapping[str, Any]) -> str:
        if self.fail_install:
            raise RuntimeError("install container failed")
        return self.digest

    async def start(self, instance_id: str, *, run_mode: RunMode) -> None:
        self.started.append(instance_id)

    async def stop(self, instance_id: str) -> None:
        self.stopped.append(instance_id)

    async def trash_volumes(self, instance_id: str) -> str | None:
        if self.fail_trash:
            raise OSError("checksum mismatch")
        self.trashed.append(instance_id)
        return f"/data/trash/20260101T000000/{instance_id}"

    async def call_reserved(self, instance_id: str, tool: str,
                            arguments: Mapping[str, Any]) -> Any:
        from mcp import Client

        self.calls.append((instance_id, tool))
        srv = self.servers[instance_id]
        async with Client(srv) as c:
            r = await c.call_tool(tool, dict(arguments))
        return r.structured_content


def trust_of(origin: SourceOrigin) -> Trust:
    return fake_trust(origin)


def make_module(tmp_path: Path, key: ServerKey, clock: FrozenClock,
                orch: FakeOrchestrator | None, **kw: Any) -> ConnectorModule:
    store, events = memory_stores()
    return build_module(store=store, event_store=events, cipher=key, signer=key,
                        secrets_file=tmp_path / "connectors" / "secrets.bin",
                        base_url="https://hub.example.test", derive_trust=trust_of,
                        drafts=kw.pop("drafts", MemoryDraftStore()), orchestrator=orch,
                        server_hosts=("hub.example.test",), clock=clock, **kw)


IMAGE = SourceOrigin(kind="image", path="/app/connectors/x", digest="sha256:" + "a" * 64)
UPLOAD = SourceOrigin(kind="upload", digest="sha256:" + "a" * 64)
PASTE = SourceOrigin(kind="paste")
