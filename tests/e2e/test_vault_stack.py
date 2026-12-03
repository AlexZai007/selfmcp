"""``make vault-stack-e2e``: the shipped compose files with vaultd in them, running.

PLAN M3 acceptance on the real stack (``deploy/compose.yaml`` + the two overlays of
``packages/vaultd``), not on a test bed: each peer container talks to the daemon over the
shared socket under its own uid, and the daemon answers by that uid.

Needs SELFMCP_VAULT_STACK_COMPOSE (set by the make target).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Any

import pytest

COMPOSE = shlex.split(os.environ.get("SELFMCP_VAULT_STACK_COMPOSE", ""))

pytestmark = [
    pytest.mark.e2e, pytest.mark.m3, pytest.mark.vault,
    pytest.mark.skipif(not COMPOSE, reason="set by `make vault-stack-e2e`"),
]

# Runs inside a peer container: every call is reported as "ok" or the vaultd error code.
PROBE = r"""
import asyncio, json, sys
from datetime import UTC, datetime, timedelta
from selfmcp_core.contracts.approvals import ApprovalTarget, ApprovalToken, TotpProof
from selfmcp_vaultd.client import VaultdClient

async def main():
    c = VaultdClient("/run/selfmcp/vault.sock", timeout=10)
    out = {}
    now = datetime.now(UTC)
    token = ApprovalToken("ch_probe", "vault.reveal", ApprovalTarget("v_none", "value"),
                          "totp", bytes(32), now, now + timedelta(seconds=60),
                          verified_by="vaultd", proof=TotpProof("000000"))
    calls = {
        "status": lambda: c.status(),
        "declare_slots": lambda: c.declare_slots("u_probe", ["key"], []),
        "set_slot": lambda: c.set_slot("u_probe", "key", sys.argv[1]),
        "resolve_slots": lambda: c.resolve_slots("u_probe", {"key": "key"}),
        "decrypt_for_reveal": lambda: c.decrypt_for_reveal("v_none", "value", token),
        "unlock": lambda: c.unlock(password="not-the-password"),
        "touch": lambda: c.touch(),
    }
    for name, call in calls.items():
        try:
            got = await call()
            out[name] = "ok"
            if name == "resolve_slots":
                out["value_matches"] = got.get("key") == sys.argv[1]
            if name == "status":
                out["state"] = got.state
        except Exception as e:
            out[name] = getattr(e, "code", type(e).__name__)
    await c.close()
    print(json.dumps(out))

asyncio.run(main())
"""


def compose(*args: str) -> str:
    r = subprocess.run([*COMPOSE, *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout


def probe(service: str, *, user: str | None = None) -> dict[str, Any]:
    value = "-".join(["stack", "probe", "value"])  # built at run time
    flags = ["-u", user] if user else []
    out = compose("exec", "-T", *flags, service, "python", "-c", PROBE, value)
    got: dict[str, Any] = json.loads(out.strip().splitlines()[-1])
    return got


def inspect(service: str) -> dict[str, Any]:
    cid = compose("ps", "-q", service).strip()
    data: dict[str, Any] = json.loads(subprocess.run(
        ["docker", "inspect", cid], capture_output=True, text=True, check=True).stdout)[0]
    return data


def test_every_peer_has_its_own_uid_and_vaultd_is_boxed_in() -> None:
    uid = {s: inspect(s)["Config"]["User"].split(":")[0]
           for s in ("app", "worker", "vaultd")}
    assert uid == {"app": "10001", "worker": "10002", "vaultd": "10010"}
    host = inspect("vaultd")["HostConfig"]
    assert host["Memory"] == host["MemorySwap"] == 320 * 1024 * 1024  # no swap
    assert host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"] and host["PidsLimit"] == 64
    inside = {m["Destination"] for m in inspect("postgres")["Mounts"]}
    assert not inside & {"/run/selfmcp", "/var/lib/selfmcp-vault"}  # not a peer
    assert "/var/lib/selfmcp-vault" not in {
        m["Destination"] for s in ("app", "worker") for m in inspect(s)["Mounts"]}


def test_app_is_the_app_and_service_secrets_need_no_unlock() -> None:
    got = probe("app")
    assert got["status"] == "ok" and got["state"] == "uninitialized"  # nobody unlocked it
    assert got["declare_slots"] == got["set_slot"] == got["touch"] == "ok"
    assert got["resolve_slots"] == "ok" and got["value_matches"] is True
    # the app may ask; without a real approval the answer is still no
    assert got["decrypt_for_reveal"] not in ("ok", "forbidden_role")
    assert got["unlock"] not in ("ok", "forbidden_role")


def test_worker_cannot_reveal_but_service_connectors_keep_their_secrets() -> None:
    probe("app")  # the slot exists
    got = probe("worker")
    assert got["status"] == "ok"
    assert got["resolve_slots"] == "ok" and got["value_matches"] is True
    for method in ("decrypt_for_reveal", "unlock", "set_slot", "declare_slots", "touch"):
        assert got[method] == "forbidden_role", (method, got)


def test_root_in_a_peer_container_is_only_the_orchestrator() -> None:
    probe("app")
    got = probe("worker", user="0:0")
    assert got["status"] == "ok" and got["resolve_slots"] == "ok"
    for method in ("decrypt_for_reveal", "unlock", "set_slot", "declare_slots", "touch"):
        assert got[method] == "forbidden_role", (method, got)


def test_the_app_registered_the_vault_tools() -> None:
    logs = compose("logs", "app")
    assert '"upstream": "vault"' in logs  # catalog synced: vault_list, vault_add, ...


def psql(sql: str) -> str:
    return compose("exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d", "selfmcp",
                   "-Atc", sql).strip()


def test_the_worker_under_its_own_uid_finishes_a_job() -> None:
    """The overlay runs the worker as 10002 (ADR 0049 #7). It must still take jobs from
    the queue and finish them; the nightly pin recompute is the job every stack has."""
    import time

    job = psql("select procrastinate_defer_jobs_v2(ARRAY[ROW('maintenance', "
               "'tiering.recompute_pins', 0, NULL, NULL, '{\"timestamp\": 0}'::jsonb, NULL, "
               "NULL)::procrastinate_job_to_defer_v2]);").strip("{}")
    assert job.isdigit(), job
    status = ""
    for _ in range(60):
        status = psql(f"select status from procrastinate_jobs where id = {int(job)}")
        if status in ("succeeded", "failed"):
            break
        time.sleep(1)
    assert status == "succeeded", (status, compose("logs", "--tail", "40", "worker")[-3000:])


def test_what_the_worker_uid_cannot_do_is_what_adr_0051_says() -> None:
    """Known limit of the overlay (ADR 0051 #5): the app writes /data as 10001 with its
    image group, the key 0600, so uid 10002 can neither read ``server.key`` nor write
    /data. When the installer (M5) fixes ownership this test fails: update the ADR."""
    r = subprocess.run([*COMPOSE, "exec", "-T", "worker", "sh", "-c",
                        "cat /data/secrets/server.key >/dev/null 2>&1 && echo key; "
                        "touch /data/.probe 2>/dev/null && echo write; true"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1000:]
    assert r.stdout.split() == [], r.stdout
