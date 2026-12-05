"""ADR 0100 on real Docker: a pasted Claude-Code-style entry that points at a local JSON
config file (two accounts and a password) runs on the server like it does locally.

The entry goes through inference (local path -> ``/config/accounts.json``), the file is
handed over as a vault value, the orchestrator mounts it read-only through the bridge, the
MCP reads both accounts; the password is in no container label and no log. The data folder
(HOME) survives a restart and is cleared into the trash on request."""

from __future__ import annotations

import json
import subprocess

import pytest

from selfmcp_core.connectors import runconf as RC
from selfmcp_core.connectors.infer import infer
from selfmcp_orchestrator.mapping import run_spec

from .conftest import Bed, call, wait_socket

pytestmark = [pytest.mark.m2a, pytest.mark.runners]

PASSWORD = "-".join(["pw", "Ie72Kd0sVb5nQx8r"])  # built: no literal
ENTRY = json.dumps({"mcpServers": {"mail": {
    "command": "uvx", "args": ["fake-mail-mcp", "--config",
                               "/Users/someone/.config/fakemail/accounts.json"]}}})
ACCOUNTS = json.dumps({"accounts": [
    {"name": "work", "user": "me@work.example", "password": PASSWORD},
    {"name": "home", "user": "me@home.example", "password": "-".join(["pw", "Lr48Wq3nTz6cYb1k"])}]})


def _spec(bed: Bed, instance: str, accounts: str):  # type: ignore[no-untyped-def]
    inf = infer(ENTRY, "owner").single
    assert inf.draft is not None and [f.path for f in inf.files] == ["/config/accounts.json"]
    # the inferred args, run by the probe fixture instead of the real package
    args = ("/app/src/probe_server.py", *inf.draft["entrypoint"]["args"])
    conf = RC.RunConf(args=args, files=(RC.RunFile(path="/config/accounts.json", secret=True,
                                                   slot="file_accounts_json"),))
    manifest = {"id": "probe", "source": {"kind": "local", "build": "python"},
                "entrypoint": {"command": "python"},
                "run": {"limits": {"memory_mb": 64, "cpus": 0.5, "pids": 64}}}
    return run_spec(manifest, instance=instance, artifact=bed.artifact,
                    secrets={"file_accounts_json": accounts}, run=conf)


async def test_config_file_with_two_accounts_and_a_secret(bed: Bed, orch) -> None:
    o, _ = orch
    spec = _spec(bed, "cfg1", ACCOUNTS)
    st = await o.start(spec)
    o.register_scrub("cfg1", RC.secret_values_in(ACCOUNTS), None)
    await wait_socket(bed, "cfg1", st.app_token)
    assert call(bed, "cfg1", st.app_token, "accounts") == "work:ok, home:ok"
    # read-only for the MCP; the bridge's file variables never reach it
    out = call(bed, "cfg1", st.app_token, "write_file", path="/config/accounts.json",
               text="{}")
    assert "PermissionError" in str(out) or "Read-only" in str(out)
    who = call(bed, "cfg1", st.app_token, "whoami")
    assert who["home"] == RC.DATA_DIR and not any(
        k.startswith("SELFMCP_BRIDGE_FILE_") for k in who["env"])
    # nothing in labels; logs scrubbed
    labels = subprocess.run(  # noqa: ASYNC221 - one short call in a test
        ["docker", "inspect", "--format", "{{json .Config.Labels}}", f"{bed.prefix}-run-cfg1"],
        capture_output=True, text=True)
    assert labels.returncode == 0 and PASSWORD not in labels.stdout
    call(bed, "cfg1", st.app_token, "log", text=f"login failed for {PASSWORD}")
    logs = await o.logs("cfg1")
    assert "login failed for" in logs and PASSWORD not in logs
    await o.stop("cfg1")


async def test_data_folder_survives_restart_and_clears_into_the_trash(bed: Bed, orch) -> None:
    o, _ = orch
    spec = _spec(bed, "cfg2", ACCOUNTS)
    st = await o.start(spec)
    await wait_socket(bed, "cfg2", st.app_token)
    assert call(bed, "cfg2", st.app_token, "write_file", path=f"{RC.DATA_DIR}/session.json",
                text='{"s": 1}') == "ok"
    st = await o.restart(spec)
    await wait_socket(bed, "cfg2", st.app_token)
    assert call(bed, "cfg2", st.app_token, "read_file",
                path=f"{RC.DATA_DIR}/session.json") == {"s": 1}
    assert await o.volume_usage("cfg2", RC.DATA_VOLUME) > 0
    res = await o.clear_volume("cfg2", RC.DATA_VOLUME)
    assert res["verified"] and res["trash"]
    st = await o.start(spec)
    await wait_socket(bed, "cfg2", st.app_token)
    out = call(bed, "cfg2", st.app_token, "read_file", path=f"{RC.DATA_DIR}/session.json")
    assert "FileNotFoundError" in str(out)
    await o.stop("cfg2")
