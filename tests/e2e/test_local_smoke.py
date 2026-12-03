"""``make local-smoke``: the Local mode stack (``make local-up``) answers on loopback.

Needs SELFMCP_LOCAL_URL (set by the make target). Uses the stack's real Postgres.
"""

from __future__ import annotations

import os
import secrets
import shlex
import subprocess
from typing import Any

import httpx
import pytest

URL = os.environ.get("SELFMCP_LOCAL_URL", "")
COMPOSE = shlex.split(os.environ.get("SELFMCP_LOCAL_COMPOSE", ""))

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not URL, reason="set by `make local-smoke` (needs `make local-up`)"),
]


def _compose(*args: str) -> str:
    if not COMPOSE:
        pytest.fail("SELFMCP_LOCAL_COMPOSE not set (run through `make local-smoke`)")
    return subprocess.run([*COMPOSE, *args], check=True, capture_output=True,
                          text=True).stdout


def test_healthz() -> None:
    resp = httpx.get(f"{URL}/healthz", timeout=10)
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_readyz_reaches_postgres() -> None:
    resp = httpx.get(f"{URL}/readyz", timeout=10)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ready"


def test_mcp_requires_auth() -> None:
    resp = httpx.post(f"{URL}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                      headers={"Accept": "application/json, text/event-stream"}, timeout=10)
    assert resp.status_code == 401, resp.text
    assert "resource_metadata" in resp.headers.get("www-authenticate", "")


def test_bound_to_loopback_only() -> None:
    out = _compose("port", "app", "8000").strip()
    assert out.startswith("127.0.0.1:"), out


def test_no_caddy_in_local_mode() -> None:
    running = _compose("ps", "--services").split()
    assert {"app", "worker", "postgres"} <= set(running)
    assert "caddy" not in running


def test_static_token_mcp_round_trip() -> None:
    """With the token from the one-shot bootstrap: server/discover, tools/list, a legacy
    client, notes_write through call_tool, and the commit is in the notes repository."""
    token = _compose("exec", "-T", "app", "sh", "-c",
                     "cat /data/secrets/local-token 2>/dev/null || true").strip()
    assert token, "local-bootstrap wrote no token (check `make local-logs`)"

    import anyio
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    note = f"AI/e2e/local-smoke-{secrets.token_hex(6)}.md"

    def http() -> httpx2.AsyncClient:
        return httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)

    async def run() -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with http() as h, Client(streamable_http_client(f"{URL}/mcp", http_client=h),
                                       mode="auto") as c:
            out["discover_ok"] = c.session.discover_result is not None
            out["tools"] = [t.name for t in (await c.list_tools()).tools]
            res = await c.call_tool("call_tool", {"name": "notes_write", "arguments": {
                "path": note, "content": "written by make local-smoke\n"}})
            out["write_error"] = bool(getattr(res, "is_error", False))
            out["write_text"] = " ".join(getattr(b, "text", "") or ""
                                         for b in res.content)[:400]
        async with http() as h, Client(streamable_http_client(f"{URL}/mcp", http_client=h),
                                       mode="legacy") as legacy:
            out["legacy_tools"] = len((await legacy.list_tools()).tools)
        return out

    out = anyio.run(run)
    assert out["discover_ok"], out
    assert out["tools"], "tools/list returned nothing"
    assert out["legacy_tools"] > 0
    assert not out["write_error"], out["write_text"]
    log = _compose("exec", "-T", "app", "git", "-C", "/data/notes", "log", "-1",
                   "--format=%an <%ae>", "--", note).strip()
    # F10: author from the credential (``owner via <client> on <device>``), never a label
    assert log.startswith("owner via ") and log.endswith(" <noreply@selfmcp.invalid>"), log
