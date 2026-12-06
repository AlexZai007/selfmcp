"""``make e2e-install-local`` (PLAN M5 Local mode, ADR 0067, ADR 0073 #2).

``selfmcp-install start --local`` as the daemon runs it, on this machine's Docker, against
the **real** server: the Local preflight (Docker checks, free port) and Local provision
(compose ``local`` profile + the vaultd overlays up, ``/healthz``, vaultd switched to its
own database role, canonical ``http://127.0.0.1:<port>/mcp``) under the own project
``selfmcp-e2elocal``; then phases 5-13 on the synthetic macOS home against that stack's
``/setup/api``: owner + vault created through vaultd with a setup token from the app
container, sign-in with the owner password and an authenticator code, device registration
and one static token per AI client bound to it (owner approval enforced by the server),
uploads, drafts, the manifest. Each client's "verify" screen makes a real MCP ``status``
call with the token the installer wrote into that client's config; ``ssh`` is skipped
and claude.ai (no local reach) is left alone.

Not proven here: Docker Desktop on Windows 11 + WSL 2 (manual, B7).

Needs Docker and SELFMCP_E2E_LOCAL=1 (set by the make target). The run's containers and
network are removed at the end (``compose down`` without ``-v``); volumes are never
removed. The compose project is per run (a fresh vault needs an empty server), named by
the run id and printed in the test output.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m5,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_LOCAL") != "1",
                       reason="set by `make e2e-install-local` (needs Docker)"),
]

ROOT = Path(__file__).resolve().parents[3]
TESTS = ROOT / "packages" / "installer" / "tests"
for p in (TESTS, TESTS / "wizard", TESTS / "flow"):
    sys.path.insert(0, str(p))

BASE_PROJECT = os.environ.get("E2E_LOCAL_PROJECT", "selfmcp-e2elocal")


def _rpc_body(resp: Any) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return dict(json.loads(line[5:]))
        raise AssertionError(resp.text[:300])
    return dict(resp.json())


def test_local_install_reaches_done_against_the_real_server(tmp_path: Path) -> None:
    import httpx
    from real_server import RealServerWorld

    from selfmcp_installer.daemon import Host, current_kind
    from selfmcp_installer.localmode.stack import LocalStack, repo_bundle, vault_overlay_dir

    # A fresh project per run: the vault and the owner are created once per server, and
    # volumes are never removed here, so a run never reuses an older run's data.
    project = f"{BASE_PROJECT}-{secrets.token_hex(3)}"
    print(f"compose project {project} (containers and network removed at the end, "
          "volumes kept)")
    calls: list[str] = []
    w: RealServerWorld | None = None

    def http(timeout: float = 60) -> Any:
        return httpx.AsyncClient(timeout=timeout)

    async def call(tok: Any, client: str) -> None:
        """What the AI client does with its config entry: one MCP ``status`` call."""
        assert w is not None
        st = w.ctx.home.load()
        assert st is not None and st.target.canonical_url
        url = st.target.canonical_url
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

    def real_host(home: Path) -> Host:
        # the real Docker runner; HOME is the synthetic home (never this machine's ~)
        return Host(kind=current_kind(), env={"HOME": str(home)})

    w = RealServerWorld("macos", tmp_path, url="", setup_token=None, http_client=http,
                        call=call, poll_sleep=lambda s: asyncio.sleep(min(s, 2)),
                        local=True, host=real_host)
    w.ctx.app_image = os.environ["SELFMCP_APP_IMAGE"]
    w.ctx.vaultd_image = os.environ["SELFMCP_VAULTD_IMAGE"]
    w.ctx.extra["compose_project"] = project
    bundle = repo_bundle()
    assert bundle is not None
    stack: LocalStack | None = None
    try:
        out = asyncio.run(w.run(budget=1200))
        st = w.ctx.home.load()
        port = (st.target.local_port if st else None) or 0
        stack = LocalStack(host=w.ctx.host, state_dir=w.ctx.home.root / "local",
                           bundle_dir=bundle, port=port, app_image=w.ctx.app_image,
                           project=project, vaultd_image=w.ctx.vaultd_image,
                           vault_dir=vault_overlay_dir(bundle))
        assert out.done, {p: (r.status, r.message) for p, r in out.phases.items()
                          if r.status != "done"}
        assert out.phases["ssh"].status == "skipped"
        url = out.target.canonical_url or ""
        assert url.startswith("http://127.0.0.1:") and url.endswith("/mcp")
        ps = w.ctx.host.runner(stack.compose("ps", "--format", "{{.Service}} {{.State}}"))
        assert "app running" in ps.text() and "vaultd running" in ps.text(), ps.text()

        # vaultd is the only reader of the vault: its own role owns the tables, and the
        # app connects as the non-superuser app role (ADR 0070)
        owner = w.ctx.host.runner(stack.compose(
            "exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d", "selfmcp", "-tAc",
            "SELECT tableowner FROM pg_tables WHERE tablename = 'vault_meta'"))
        assert owner.text().strip() == "selfmcp_vault", owner.text()
        logs = w.ctx.host.runner(stack.compose("logs", "--no-color", "vaultd"))
        text = logs.text()
        assert "'exclusive': True" in text or '"exclusive": true' in text, text[-2000:]

        # the owner and approvals came from the real server: one device, every local
        # client token bound to it, claude.ai left alone
        assert out.upload is not None and out.upload.device_id is not None
        assert sorted(calls) == ["claude_code", "codex", "cursor", "opencode"]
        rewritten = {c.client for c in out.clients}
        assert "claude_desktop" not in rewritten
        assert all(c.verified for c in out.clients)
        assert out.phases["verify"].detail["manifest_ok"] is True

        from selfmcp_installer.contracts.state import dump_state

        raw = dump_state(out).decode() + w.ctx.home.log_path.read_text()[len(w.log_before):]
        for p in w.fx.expected["planted"]:
            assert w.fx.values[p["id"]] not in raw, p["id"]
        assert w.trash.sent == []
        assert any(d.startswith(b"%PDF") for d in w.kit.values())
    finally:
        if stack is None:
            st = w.ctx.home.load()
            stack = LocalStack(host=w.ctx.host, state_dir=w.ctx.home.root / "local",
                               bundle_dir=bundle, port=(st.target.local_port if st else 0)
                               or 0, app_image=w.ctx.app_image, project=project,
                               vaultd_image=w.ctx.vaultd_image,
                               vault_dir=vault_overlay_dir(bundle))
        if stack.env_file.is_file():
            # this run's own containers and network; never `-v`: volumes stay
            w.ctx.host.runner(stack.compose("down"), timeout=300)
