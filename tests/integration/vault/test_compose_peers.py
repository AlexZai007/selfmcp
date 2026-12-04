"""Deploy-level check of vaultd's peers (PLAN M3: "peer worker cannot decrypt_for_reveal").

The role comes from the peer uid, so the proof in the container bed only carries over to
the shipped stack if the shipped compose files give every role its own uid and mount the
socket nowhere else. This reads the merged configuration Docker Compose would run
(``docker compose config``; nothing is started) and compares it with
``SELFMCP_VAULTD_PEERS``.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest

from selfmcp_core.contracts.vault import RPC_METHODS
from selfmcp_vaultd.settings import parse_peers

pytestmark = [pytest.mark.m3, pytest.mark.vault, pytest.mark.integration]

ROOT = Path(__file__).resolve().parents[3]
FILES = ("deploy/compose.yaml", "packages/vaultd/compose.vaultd.yaml",
         "packages/vaultd/compose.peers.yaml")
SOCKET_GROUP = "10010"


def _config(tmp_path: Path, *files: str) -> dict:
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode != 0:
        if os.environ.get("SELFMCP_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker Compose is required (SELFMCP_REQUIRE_DOCKER=1)")
        pytest.skip("Docker Compose is not available")
    env_file = tmp_path / "app.env"
    env_file.write_text("")
    args = [a for f in files for a in ("-f", f)]
    r = subprocess.run(
        ["docker", "compose", "-p", "selfmcp-cfg" + secrets.token_hex(3), *args,
         "--profile", "connectors", "--profile", "cloud", "--profile", "local",
         "config", "--format", "json"],
        capture_output=True, text=True, cwd=ROOT,
        env={**{k: v for k, v in os.environ.items() if not k.startswith("SELFMCP_")},
             "POSTGRES_PASSWORD": secrets.token_hex(8),
             "SELFMCP_APP_DB_PASSWORD": secrets.token_hex(8),  # ADR 0070
             "SELFMCP_PUBLIC_URL": "https://hub.test",
             "SELFMCP_APP_ENV_FILE": str(env_file)})
    assert r.returncode == 0, r.stderr[-1500:]
    return dict(json.loads(r.stdout)["services"])


def _mounts_socket(service: dict) -> bool:
    return any(v.get("source") == "vault-sock" for v in service.get("volumes", []))


def _uid(service: dict) -> int:
    return int(str(service["user"]).split(":")[0])


def test_shipped_compose_gives_every_vault_role_its_own_uid(tmp_path):
    services = _config(tmp_path, *FILES)
    peers = parse_peers(services["vaultd"]["environment"]["SELFMCP_VAULTD_PEERS"])
    roles = {role: uid for uid, role in peers.items()}
    assert set(roles) == {"app", "worker", "orchestrator"}

    # the socket is mounted into the daemon and its three peers, and nowhere else
    assert {n for n, s in services.items() if _mounts_socket(s)} == {
        "vaultd", "app", "worker", "orchestrator"}
    for role, uid in roles.items():
        svc = services[role]
        assert _uid(svc) == uid, f"{role} runs as uid {svc.get('user')}, vaultd expects {uid}"
        if uid != 0:
            assert SOCKET_GROUP in [str(g) for g in svc.get("group_add", [])], role
    assert len({_uid(services[r]) for r in roles}) == 3  # no two roles behind one uid
    assert _uid(services["vaultd"]) not in roles.values()
    # the server key is mounted into vaultd only
    assert [n for n, s in services.items()
            if any(v.get("source") == "vault-keys" for v in s.get("volumes", []))] == ["vaultd"]

    # uid 0 is a peer only as the orchestrator, the smallest role there is: whatever root
    # in a peer container may call, the worker may call too
    allowed = {r: {n for n, m in RPC_METHODS.items() if m.allows(r)} for r in roles}
    assert roles["orchestrator"] == 0 and roles["app"] != 0 and roles["worker"] != 0
    assert allowed["orchestrator"] <= allowed["worker"] <= allowed["app"]
    assert allowed["orchestrator"] == {"status", "list_meta", "resolve_slots"}


def test_without_the_peers_file_nobody_but_vaultd_sees_the_socket(tmp_path):
    """The base stack alone never wires a peer by accident (same uid for app and worker)."""
    services = _config(tmp_path, *FILES[:2])
    assert {n for n, s in services.items() if _mounts_socket(s)} == {"vaultd"}
