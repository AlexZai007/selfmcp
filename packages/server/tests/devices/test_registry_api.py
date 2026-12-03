"""Device registry, ``POST /api/device/facts`` and the ``selfmcp device`` CLI (memory and
Postgres)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from selfmcp_server.auth.service import AuthService
from selfmcp_server.devices.cli import build_device_cli, issue_helper_token
from selfmcp_server.devices.registry import DeviceError, DeviceRegistryExt

from .conftest import H

pytestmark = [pytest.mark.devices, pytest.mark.m2a]


def _facts(h: H, token: str, body: object) -> tuple[int, dict[str, object]]:
    r = h.client.post("/api/device/facts", json=body,
                      headers={"Authorization": f"Bearer {token}"})
    return r.status_code, r.json()


def test_registry_add_list_rename_revoke(h: H) -> None:
    d = h.device("work-laptop", os="macos")
    with pytest.raises(DeviceError):
        h.device("WORK-LAPTOP")
    with pytest.raises(DeviceError):
        h.call(h.reg.add, principal_id="guest:" + str(uuid.uuid4()), name="g",
               kind="computer", approved_by="cli")
    with pytest.raises(DeviceError):
        h.call(h.reg.add, principal_id="owner", name="x", kind="server", approved_by="cli")
    with pytest.raises(DeviceError):
        h.call(h.reg.add, principal_id="owner", name="x", kind="computer",
               approved_by="client")
    with pytest.raises(DeviceError):
        h.call(h.reg.add, principal_id="owner", name="x", kind="computer", os="beos",
               approved_by="cli")
    other = h.device("desktop")
    with pytest.raises(DeviceError):
        h.call(h.reg.rename, other.id, "Work-Laptop")  # names stay unique on rename
    assert h.call(h.reg.rename, d.id, "WORK-laptop").name == "WORK-laptop"  # own name ok
    renamed = h.call(h.reg.rename, d.id, "laptop")
    assert renamed.id == d.id and renamed.name == "laptop"
    h.call(h.reg.revoke, other.id)
    tok = h.static_token(device_id=d.id)
    assert h.whoami(tok).status_code == 200
    assert h.call(h.reg.revoke, d.id) == 1
    assert h.whoami(tok).status_code == 401  # IMP-9: revoked device -> tokens stop
    assert [x.name for x in h.call(h.reg.list, "owner")] == []
    assert [x.name for x in h.call(h.reg.list, "owner", include_revoked=True)] == [
        "laptop", "desktop"]
    assert h.device("laptop").name == "laptop"  # a revoked device's name is free again


def test_report_facts_replaces_keys_and_never_on_revoked(h: H) -> None:
    d = h.device("pc")
    h.call(h.reg.report_facts, d.id, {"apps": ["safari", "chrome"], "os": "macos"},
           source="owner")
    rep = h.call(h.reg.report_facts, d.id, {"apps": ["obsidian"]}, source="helper")
    assert len(rep.accepted) == 1
    got = h.call(h.reg.get, d.id)
    assert got.values("apps") == {"obsidian"} and got.values("os") == {"macos"}
    h.call(h.reg.revoke, d.id)
    with pytest.raises(DeviceError):
        h.call(h.reg.report_facts, d.id, {"apps": ["x"]}, source="owner")


def test_facts_endpoint_accepts_only_helper_token_for_own_device(h: H) -> None:
    d = h.device("pc")
    other = h.device("other")
    helper = h.call(issue_helper_token, h.svc, h.reg, d.id)
    code, body = _facts(h, helper, {"facts": {"apps": ["safari", "<x>"], "role": "admin"}})
    assert code == 200 and body == {"device_id": str(d.id), "accepted": 1, "dropped": 2}
    code, _ = _facts(h, helper, {"device_id": str(other.id), "facts": {"apps": ["chrome"]}})
    assert code == 403
    assert h.call(h.reg.get, other.id).facts == ()
    # Owner Full-assistant / mcp token on the same device: refused (ADR 0020 #30).
    full = h.static_token(device_id=d.id, preset="full")
    code, body = _facts(h, full, {"facts": {"apps": ["chrome"]}})
    assert code == 403 and body["error"] == "insufficient_scope"
    # No token / bad token.
    assert h.client.post("/api/device/facts", json={"facts": {}}).status_code == 401
    assert _facts(h, "smcp_st_nope", {"facts": {}})[0] == 401
    # Bad bodies.
    assert _facts(h, helper, {"facts": ["apps"]})[0] == 400
    r = h.client.post("/api/device/facts", content=b"x" * 20000,
                      headers={"Authorization": f"Bearer {helper}"})
    assert r.status_code == 413


def test_helper_token_cannot_use_mcp_and_dies_with_device(h: H) -> None:
    d = h.device("pc")
    helper = h.call(issue_helper_token, h.svc, h.reg, d.id)
    assert h.whoami(helper).status_code == 401  # facts-only token is not an MCP token
    h.call(h.reg.revoke, d.id)
    assert _facts(h, helper, {"facts": {"apps": ["chrome"]}})[0] == 401


def test_static_token_bound_to_device_and_legacy_token_unknown(h: H) -> None:
    d = h.device("pc")
    bound = h.whoami(h.static_token(device_id=d.id, family="codex")).json()
    assert bound["device"]["id"] == str(d.id)
    assert bound["client_verified"] is True  # owner-issued static token
    legacy = h.whoami(h.static_token()).json()
    assert legacy["device"] is None and legacy["device_id"] is None
    assert legacy["others"] == ["pc"]


def test_cli_device_commands(h: H, tmp_path: Path) -> None:
    @asynccontextmanager
    async def source() -> AsyncIterator[tuple[AuthService, DeviceRegistryExt]]:
        yield h.svc, h.reg

    if h.kind == "sql":
        pytest.skip("CLI runs its own event loop; covered with the memory store")
    app = build_device_cli(source)
    run = CliRunner().invoke
    r = run(app, ["add", "--name", "work-laptop", "--os", "macos",
                  "--token-file", str(tmp_path / "tok"), "--scopes", "read-only"])
    assert r.exit_code == 0, r.output
    dev_id = r.output.strip().splitlines()[0]
    token = (tmp_path / "tok").read_text().strip()
    assert h.whoami(token).json()["device"]["name"] == "work-laptop"
    assert run(app, ["facts", dev_id, "apps=safari", "apps=<x>"]).output.strip() == (
        "accepted 1, dropped 1")
    out = run(app, ["list"]).output
    assert "work-laptop" in out and "apps=safari" in out and "\t1\t" in out
    assert run(app, ["rename", dev_id, "laptop"]).exit_code == 0
    r = run(app, ["helper-token", dev_id])
    assert r.exit_code == 0 and r.output.startswith("smcp_st_")
    assert run(app, ["add", "--name", "bad<name>"]).exit_code == 2
    assert run(app, ["add", "--name", "x", "--kind", "server"]).exit_code != 0
    assert run(app, ["add", "--name", "x", "--os", "beos"]).exit_code != 0
    # A bad token option fails before the device exists, so a re-run works.
    for bad in (["--expires", "999d"], ["--family", "nope"], ["--scopes", "nope"],
                ["--mode", "nope"]):
        r = run(app, ["add", "--name", "atomic", "--token-file", str(tmp_path / "t2"), *bad])
        assert r.exit_code == 2, (bad, r.output)
    assert "atomic" not in run(app, ["list"]).output
    r = run(app, ["revoke", dev_id])
    assert r.exit_code == 0 and "2 connection(s) revoked" in r.output
    assert h.whoami(token).status_code == 401
    assert run(app, ["revoke", str(uuid.uuid4())]).exit_code == 2
