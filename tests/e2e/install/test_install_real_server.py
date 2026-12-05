"""``make e2e-install``, the whole install against the real server (ADR 0071).

A fresh fake VPS goes through phases 1/3/4 (as in ``test_install_provision.py``); then
the daemon runs phases 5-13 on the macOS synthetic home against the stack it just
deployed, over HTTPS with the pebble-issued certificate: owner setup with a setup token
from ``selfmcp admin setup-token`` on the server, sign-in with the owner password and an
authenticator code, device registration and tokens (owner approval enforced by the
server), uploads, drafts, the manifest and the backup status, all on Postgres + vaultd.
Each AI client's "verify" screen makes a real MCP ``status`` call with a token the
server issued for this device; claude.ai (needs a real account) is skipped.

Needs Docker (privileged containers) and SELFMCP_E2E_INSTALL=1 (set by the make target).
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m5,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_INSTALL") != "1",
                       reason="set by `make e2e-install` (needs Docker)"),
]

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TESTS = ROOT / "packages" / "installer" / "tests"
for p in (HERE, TESTS, TESTS / "wizard", TESTS / "flow"):
    sys.path.insert(0, str(p))


@pytest.fixture(scope="module")
def bed(tmp_path_factory: pytest.TempPathFactory) -> Any:
    import harness_install as h
    from pydantic import SecretStr
    from test_install_provision import flow, new_state

    from selfmcp_installer.contracts.phase import step
    from selfmcp_installer.provision import phase_set
    from selfmcp_installer.testing.fakes import FakeWizard

    h.up()
    ctx = flow(h, h.provision_extra())
    state = new_state(h)
    ctx.home.save(state)
    phases = {p.id: p for p in phase_set.phases(ctx)}
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check",
                                      "password": SecretStr(h.root_password())}})

    async def go() -> Any:
        s = state
        for pid in ("preflight", "ssh", "provision"):
            s = await step(phases[pid], s, wiz)
            assert s.phases[pid].status == "done", s.phases[pid].message
        return s

    final = asyncio.run(go())
    assert final.target.canonical_url == f"https://{h.SSLIP}/mcp"
    return h, final.target.canonical_url


def transport_for(h: Any) -> Any:
    """Reach ``https://<sslip>`` at the bed's published port: the URL keeps its name (Host
    header, SNI, certificate check against pebble's root), only the socket goes to
    127.0.0.1."""
    import httpx

    ctx = ssl.create_default_context(cafile=str(h.issuing_root(15000)))

    class Mapped(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            name = request.url.host
            if name == h.SSLIP:
                request.extensions = {**request.extensions, "sni_hostname": name}
                request.url = request.url.copy_with(host="127.0.0.1", port=h.HTTPS_PORT)
                request.headers["Host"] = name
            return await super().handle_async_request(request)

    return lambda timeout=60: httpx.AsyncClient(transport=Mapped(verify=ctx),
                                                timeout=timeout)


def _rpc_body(resp: Any) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return dict(json.loads(line[5:]))
        raise AssertionError(resp.text[:300])
    return dict(resp.json())


def test_whole_install_against_the_deployed_server(bed: Any, tmp_path: Path) -> None:
    from pydantic import SecretStr
    from real_server import RealServerWorld

    h, url = bed
    http = transport_for(h)
    calls: list[str] = []

    async def setup_token() -> SecretStr:
        out = await asyncio.to_thread(
            h.bed_exec, "cd /opt/selfmcp && docker compose exec -T app selfmcp admin "
                        "setup-token")
        return SecretStr(out.strip().splitlines()[-1].strip())

    async def call(tok: Any, client: str) -> None:
        """What the AI client does after its login: one MCP ``status`` call."""
        bearer = {"Authorization": f"Bearer {tok.token.get_secret_value()}",
                  "Accept": "application/json, text/event-stream"}
        async with http() as c:
            r = await c.post(url, headers=bearer, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": f"e2e-{client}", "version": "0"}}})
            assert r.status_code == 200, (r.status_code, r.text[:300])
            sid = r.headers.get("mcp-session-id")
            hdr = {**bearer, **({"Mcp-Session-Id": sid} if sid else {})}
            r = await c.post(url, headers=hdr, json={"jsonrpc": "2.0",
                                                     "method": "notifications/initialized"})
            assert r.status_code in (200, 202), r.status_code
            r = await c.post(url, headers=hdr, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "status", "arguments": {}}})
            assert r.status_code == 200, (r.status_code, r.text[:300])
            body = _rpc_body(r)
            assert "result" in body and not body["result"].get("isError"), body
        calls.append(client)

    w = RealServerWorld("macos", tmp_path, url=url, setup_token=setup_token,
                        http_client=http, call=call,
                        poll_sleep=lambda s: asyncio.sleep(min(s, 2)))
    out = asyncio.run(w.run(budget=900))
    assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                      if r.status != "done"}
    exp = w.fx.expected

    # owner approval came from a real sign-in: one device, every token bound to it
    assert out.upload is not None and out.upload.device_id is not None
    assert sorted(calls) == ["claude_code", "codex", "cursor", "opencode"]
    for c in out.clients:
        assert c.verified == (c.client != "claude_desktop"), c.client
    verify = out.phases["verify"].detail
    assert verify["manifest_ok"] is True and verify["restic_verified"] is False
    # connect path (ADR 0103): what the server took has a draft; a bed without the
    # connector runtime takes remote MCPs only, the rest stay in the clients
    from selfmcp_installer.migrate.ledger import LANDED

    led = json.loads((w.ctx.home.root / "migration.json").read_text())
    landed = [r for r in led["connected"].values() if r["status"] in LANDED]
    assert landed and len(led["connected"]) == len(exp["drafts"])
    assert len(await_drafts(h)) >= len(landed)

    # nothing planted reached the installer's state or log; no backup -> nothing trashed
    from selfmcp_installer.contracts.state import dump_state

    raw = dump_state(out).decode() + w.ctx.home.log_path.read_text()[len(w.log_before):]
    for p in exp["planted"]:
        assert w.fx.values[p["id"]] not in raw, p["id"]
    assert w.trash.sent == []
    assert any(d.startswith(b"%PDF") for d in w.kit.values())


def await_drafts(h: Any) -> list[str]:
    """Owner-channel draft files in the server's connectors store (``FileDraftStore``)."""
    out = h.bed_exec("cd /opt/selfmcp && docker compose exec -T app sh -c "
                     "'grep -l \"owner\" /data/connectors/drafts/*.json'", check=False)
    return [ln for ln in out.split() if ln.endswith(".json")]
