"""The updater's health gate, app side (ARCH §14.1 O17; ADR 0074 #3, ADR 0076).

``prepare`` runs in the **old** version before maintenance: a read-only static token
(1 day), one OAuth grant of a confidential health client (code + PKCE in-process, then a
refresh token), and the service instances that are running. ``run`` runs in the **new**
version and checks, over HTTP on loopback like a client would:

- ``healthz``: ``GET /healthz`` answers 200;
- ``discover``: an MCP client gets ``server/discover``;
- ``tools_list``: ``tools/list`` with the static token made by the old version;
- ``oauth_refresh``: the refresh token made by the old version rotates at
  ``/oauth/token``, and the new access token lists tools (clients stay logged in);
- ``service_connectors``: every service instance that ran before is ``running``;
- ``vaultd``: when the old version reached vaultd, the new one does too, and the server-key
  class is usable again if it was (a recreated vaultd may stay locked until the owner
  unlocks it; that is expected, ADR 0081 #4).

``cleanup`` revokes both grants. Secrets come and go on stdin/stdout of the CLI only.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from selfmcp_core.contracts.updater import HEALTH_CHECKS, HealthCheckName

HEALTH_LABEL = "SelfMCP updater health check"
REDIRECT_URI = "http://127.0.0.1/selfmcp-updater-health"
STATIC_TTL = "1d"
CHECK_TIMEOUT_S = 20.0


def _b64url(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def service_instances(mod: Any) -> list[str]:
    """Service instances whose state is ``running`` (what must run again after)."""
    if mod is None:
        return []
    out: list[str] = []
    for inst in await mod.registry.instances():
        if inst.state == "running" and await mod.registry.store.run_mode(inst.id) == "service":
            out.append(inst.id)
    return sorted(out)


async def vault_probe(vault: Any) -> dict[str, Any] | None:
    """vaultd as this version sees it (no secrets): ``None`` when the vault is off."""
    if vault is None:
        return None
    try:
        st = await asyncio.wait_for(vault.status(), CHECK_TIMEOUT_S)
    except Exception:
        return {"reachable": False, "service_ready": False}
    return {"reachable": True, "service_ready": bool(st.service_ready)}


async def prepare(svc: Any, mod: Any, vault: Any = None) -> dict[str, Any]:
    from selfmcp_server.auth import scopes as sc
    from selfmcp_server.auth.crypto import token_hash
    from selfmcp_server.auth.service import connection_id_for_code

    issued = await svc.create_static_token(label=HEALTH_LABEL, mode="compact",
                                           expires=STATIC_TTL, preset="read-only")
    out: dict[str, Any] = {"static_token": issued.token, "oauth": None,
                           "connections": [str(issued.connection.id)],
                           "services": await service_instances(mod),
                           "vault": await vault_probe(vault)}
    owner = await svc.store.get_owner()
    if owner is None:  # no owner yet (fresh install): nothing to sign in as
        return out
    reg = await svc.clients.register({
        "client_name": HEALTH_LABEL, "redirect_uris": [REDIRECT_URI],
        "token_endpoint_auth_method": "client_secret_post",
        "grant_types": ["authorization_code", "refresh_token"]})
    client = await svc.clients.get(reg["client_id"], fetch=False)
    verifier = secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    code = await svc.issue_code(client=client, owner=owner, redirect_uri=REDIRECT_URI,
                                code_challenge=challenge, resource=svc.resource,
                                scopes=sc.consent_scopes("read-only"), label=HEALTH_LABEL,
                                mode="compact")
    body = await svc.exchange_code(client, code=code, code_verifier=verifier,
                                   redirect_uri=REDIRECT_URI, resource=None)
    out["oauth"] = {"client_id": reg["client_id"], "client_secret": reg["client_secret"],
                    "refresh_token": body["refresh_token"]}
    out["connections"].append(str(connection_id_for_code(token_hash(code))))
    return out


async def cleanup(svc: Any, connections: Sequence[str]) -> list[str]:
    import uuid

    done: list[str] = []
    for c in connections:
        try:
            if await svc.revoke_connection(uuid.UUID(str(c))):
                done.append(str(c))
        except ValueError:
            continue
    return done


# ------------------------------------------------------------------ the checks

async def _mcp(base: str, token: str, *, discover: bool) -> tuple[bool, str]:
    import mcp_types as types
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {"Authorization": f"Bearer {token}"}
    async with (create_mcp_http_client(headers=headers) as http,
                Client(streamable_http_client(f"{base}/mcp", http_client=http), mode="auto",
                       client_info=types.Implementation(name="selfmcp-updater", version="1"),
                       cache=None) as c):
        if discover:
            ok = c.session.discover_result is not None
            return ok, "" if ok else "server/discover gave no result"
        tools = (await c.list_tools()).tools
        return bool(tools), f"{len(tools)} tools" if tools else "no tools listed"


async def _guarded(name: HealthCheckName, fn: Callable[[], Awaitable[tuple[bool, str]]],
                   ) -> dict[str, Any]:
    try:
        ok, detail = await asyncio.wait_for(fn(), CHECK_TIMEOUT_S)
    except Exception as exc:
        ok, detail = False, f"{type(exc).__name__}"
    return {"name": name, "ok": ok, "detail": detail[:200]}


async def run(probe: dict[str, Any], *, base: str, status: Callable[[str], Awaitable[str]]
              | None, transport: httpx.AsyncBaseTransport | None = None,
              vault: Any = None) -> dict[str, Any]:
    """One pass over every check. ``status(instance)`` answers the runner state."""
    results: list[dict[str, Any]] = []
    rotated: dict[str, str] = {}

    async def healthz() -> tuple[bool, str]:
        async with httpx.AsyncClient(timeout=10, transport=transport) as h:
            r = await h.get(f"{base}/healthz")
        return r.status_code == 200, f"HTTP {r.status_code}"

    static = probe.get("static_token")

    async def discover() -> tuple[bool, str]:
        if not static:
            return False, "no token from the previous version"
        return await _mcp(base, str(static), discover=True)

    async def tools_list() -> tuple[bool, str]:
        if not static:
            return False, "no token from the previous version"
        return await _mcp(base, str(static), discover=False)

    async def oauth_refresh() -> tuple[bool, str]:
        o = probe.get("oauth")
        if not o:
            return True, "no owner yet: nothing to refresh"
        async with httpx.AsyncClient(timeout=10, transport=transport) as h:
            r = await h.post(f"{base}/oauth/token", data={
                "grant_type": "refresh_token", "refresh_token": o["refresh_token"],
                "client_id": o["client_id"], "client_secret": o["client_secret"]})
        if r.status_code != 200:
            return False, f"HTTP {r.status_code}"
        body = r.json()
        rotated["refresh_token"] = str(body.get("refresh_token") or "")
        ok, detail = await _mcp(base, str(body.get("access_token")), discover=False)
        return ok, "refreshed; " + detail

    async def services() -> tuple[bool, str]:
        want = [str(s) for s in probe.get("services") or []]
        if not want:
            return True, "no service connectors"
        if status is None:
            return False, "connectors are not available in this version"
        down = [s for s in want if await status(s) != "running"]
        return not down, ("down: " + ", ".join(down)) if down else f"{len(want)} running"

    async def vaultd() -> tuple[bool, str]:
        before = probe.get("vault")
        if not isinstance(before, dict) or not before.get("reachable"):
            return True, "vault was off or unreachable before the update"
        if vault is None:
            return False, "the vault is not wired in this version"
        now = await vault_probe(vault)
        if not now or not now["reachable"]:
            return False, "vaultd does not answer"
        if before.get("service_ready") and not now["service_ready"]:
            return False, "vaultd answers but its server-key class is not ready"
        return True, "vaultd answers"

    checks: dict[HealthCheckName, Callable[[], Awaitable[tuple[bool, str]]]] = {
        "healthz": healthz, "discover": discover, "tools_list": tools_list,
        "oauth_refresh": oauth_refresh, "service_connectors": services, "vaultd": vaultd}
    for name in HEALTH_CHECKS:
        results.append(await _guarded(name, checks[name]))
    out: dict[str, Any] = {"results": results, "ok": all(r["ok"] for r in results)}
    if rotated.get("refresh_token"):
        out["refresh_token"] = rotated["refresh_token"]
    return out
