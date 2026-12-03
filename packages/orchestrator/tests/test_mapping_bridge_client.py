"""Manifest -> RunSpec mapping, and the app-side bridge client against a real bridge."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from selfmcp_bridge import Bridge, Config
from selfmcp_orchestrator.bridge_client import BridgeClient, BridgeError
from selfmcp_orchestrator.mapping import MappingError, run_spec

MAIL = {
    "id": "mail", "transport": "stdio",
    "source": {"kind": "local", "build": "python"},
    "entrypoint": {"command": "python", "args": ["-m", "selfmcp_mail", "--host",
                                                 "{config.imap_host}"]},
    "secrets": [{"name": "password", "inject": "env", "env": "MAIL_PASSWORD"},
                {"name": "token", "inject": "env", "env": "MAIL_TOKEN", "output": True}],
    "run": {"mode": "service", "limits": {"memory_mb": 64, "cpus": 0.25, "pids": 64}},
    "volumes": [{"name": "cache", "path": "/var/lib/connector", "size_mb": 50}],
    "network": {"egress": "allow", "hosts": ["{config.imap_host}:993", "203.0.113.0/24"]},
    "events": [{"type": "mail.received"}],
}


def test_manifest_to_run_spec():
    s = run_spec(MAIL, instance="mail_work", artifact="ab" * 12,
                 config={"imap_host": "imap.example.com"}, secrets={"password": "pw-1234"})
    assert s.command == ("python", "-m", "selfmcp_mail", "--host", "imap.example.com")
    assert s.secret_env == {"MAIL_PASSWORD": "pw-1234"}
    assert s.network.hosts == ("imap.example.com:993",)
    assert s.network.cidrs == ("203.0.113.0/24",)
    assert s.event_types == ("mail.received",) and s.output_slots == ("token",)
    assert s.mode == "service" and s.limits.memory_mb == 64


def test_mapping_errors():
    with pytest.raises(MappingError):
        run_spec(MAIL, instance="m", artifact="ab" * 12, config={})
    with pytest.raises(MappingError):
        run_spec({**MAIL, "transport": "streamable-http"}, instance="m", artifact="ab" * 12,
                 config={"imap_host": "h.example.com"})


FAKE = str(Path(__file__).parents[2] / "bridge" / "tests" / "fake_stdio_mcp.py")


async def test_bridge_client_roundtrip():
    d = tempfile.mkdtemp(prefix="sc", dir="/tmp")
    os.makedirs(f"{d}/inst")
    cfg = Config(socket_path=f"{d}/inst/bridge.sock", app_token="tok-" * 8, loopback_port=0,
                 connector_token="c", child_uid=None, bridge_uid=None, call_timeout_s=5,
                 argv=[sys.executable, FAKE])
    b = Bridge(cfg)
    t = threading.Thread(target=b.run, daemon=True)
    t.start()
    try:
        assert await asyncio.to_thread(b.ready.wait, 5)
        bc = BridgeClient(d)
        res = await bc.call_tool("inst/bridge.sock", cfg.app_token, "echo", {"text": "x"})
        assert res["result"]["content"][0]["text"] == "x"
        page = await bc.events("inst/bridge.sock", cfg.app_token, wait_s=0)
        assert page["events"] == []
        with pytest.raises(BridgeError) as e:
            await bc.health("inst/bridge.sock", "wrong")
        assert e.value.status == 401
        with pytest.raises(BridgeError):
            await bc.health("../escape/bridge.sock", cfg.app_token)
    finally:
        if b.proc:
            b.proc.kill()
        await asyncio.to_thread(t.join, 5)
        shutil.rmtree(d, ignore_errors=True)


REPO = Path(__file__).resolve().parents[3]
MANIFESTS = sorted(p for p in (REPO / "connectors").rglob("selfmcp.connector.yaml")
                   if "node_modules" not in p.parts and "variants" not in p.parts)
MAIL_CONFIG = {"provider": "custom", "email": "owner@example.org", "username": "",
               "imap_host": "imap.example.org", "smtp_host": "smtp.example.org",
               "imap_port": 993, "smtp_port": 587}


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.parent.name)
def test_every_repo_connector_maps_to_a_run_spec(path):
    """WS-C1/WS-C4 ids (`fx-echo`, `mail`) are valid here (blocker: was [a-z0-9_])."""
    import yaml

    m = yaml.safe_load(path.read_text())
    props = ((m.get("config") or {}).get("properties") or {})
    config = {k: v.get("default", "") for k, v in props.items()}
    if m["id"] == "mail":
        config.update(MAIL_CONFIG)
    oci = (m.get("source") or {}).get("kind") == "oci"
    s = run_spec(m, instance="u_ab12cd", artifact=None if oci else "ab" * 12, config=config,
                 image="registry.test:5000/x@sha256:" + "0" * 64 if oci else None)
    assert s.connector == m["id"]
    if m["id"] == "mail":
        assert s.network.egress == "allow" and s.network.cidrs == ()
        assert s.network.hosts == ("imap.example.org", "smtp.example.org")  # any port


def test_connector_rule_matches_core():
    core = pytest.importorskip("selfmcp_core.connectors._text")
    from selfmcp_orchestrator.models import CONNECTOR_RE

    assert CONNECTOR_RE.pattern == core.CONNECTOR_ID.pattern


@pytest.mark.parametrize("value", ["localhost", "db", "db.internal", "nas.lan", "2130706433",
                                   "0x7f.1", "127.1", "*.com", "app.localhost"])
def test_config_host_must_be_a_public_name(value):
    """M2a review #6: ``{config.x}`` in network.hosts cannot point at internal names, integer
    IPv4 forms or a whole TLD."""
    with pytest.raises(MappingError):
        run_spec(MAIL, instance="mail_a", artifact="ab" * 12, config={"imap_host": value},
                 secrets={"password": "pw-1234"})


def test_orchestrator_refuses_numeric_and_tld_wildcard_hosts():
    from selfmcp_orchestrator.models import Network

    for bad in ("2130706433", "0x7f.1:993", "*.com"):
        with pytest.raises(ValueError):
            Network(egress="allow", hosts=(bad,))
    assert Network(egress="allow", hosts=("verdaccio:4873",)).hosts  # test registries


CURATED_NPM = {"id": "memory", "transport": "stdio",
               "source": {"kind": "npm", "identifier": "@example/server-memory",
                          "version": "1.0.0"},
               "entrypoint": {"env": {"MEMORY_FILE_PATH": "/data/memory/memory.json"}},
               "run": {"limits": {"memory_mb": 160}}}


def test_launcher_and_entrypoint_env_for_packages_without_a_command():
    """Curated npm/PyPI entries name no command: the install's launcher runs (ADR 0057)."""
    s = run_spec(CURATED_NPM, instance="u_memory", artifact="ab" * 12,
                 launcher="mcp-server-memory")
    assert s.command == ("mcp-server-memory",)
    assert s.env == {"MEMORY_FILE_PATH": "/data/memory/memory.json"}
    assert s.limits.memory_mb == 160 and s.runtime == "node"
    with pytest.raises(MappingError, match="launcher"):
        run_spec(CURATED_NPM, instance="u_memory", artifact="ab" * 12)
    with_cmd = {**CURATED_NPM, "entrypoint": {"command": "node", "args": ["x.js"]}}
    assert run_spec(with_cmd, instance="u_memory", artifact="ab" * 12,
                    launcher="ignored").command == ("node", "x.js")


def test_dockerfile_builds_run_as_oci_with_approved_registries():
    m = {"id": "built", "source": {"kind": "git", "build": "dockerfile"},
         "entrypoint": {"command": "python", "args": ["-m", "built"]}}
    s = run_spec(m, instance="u_built", artifact=None, image="sha256:" + "b" * 64)
    assert s.runtime == "oci" and s.image == "sha256:" + "b" * 64
    o = {"id": "pulled", "source": {"kind": "oci"}, "entrypoint": {"command": "srv"}}
    s = run_spec(o, instance="u_p", artifact=None,
                 image="quay.example.net/a/b@sha256:" + "c" * 64,
                 approved_registries=["quay.example.net"])
    assert s.approved_registries == ("quay.example.net",)
