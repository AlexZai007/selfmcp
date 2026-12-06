"""What a tester and the owner do over HTTPS against a SelfMCP Cloud host (ADR 0104):
console setup and sign-in, invites, sign-up, the owner setup on the tenant's own server,
an MCP call. Shared by the fake-VPS e2e and the real deploy check.

``connect`` maps every host name to one address (the fake VPS's published 443, or the real
server), so no DNS is needed; SNI and Host stay the real names.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpcore
import httpx
import pyotp


class _Resolve(httpcore.NetworkBackend):
    def __init__(self, addr: str, port: int) -> None:
        self.addr, self.port = addr, port
        self.inner = httpcore.SyncBackend()

    def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:
        return self.inner.connect_tcp(self.addr, self.port, timeout, local_address,
                                      socket_options)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def connect(addr: str, port: int = 443, *, verify: bool = True) -> httpx.Client:
    transport = httpx.HTTPTransport(verify=verify)
    transport._pool._network_backend = _Resolve(addr, port)
    return httpx.Client(transport=transport, timeout=60, follow_redirects=False)


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, html[:400]
    return m.group(1)


class Console:
    def __init__(self, c: httpx.Client, admin_host: str) -> None:
        self.c, self.base = c, f"https://{admin_host}"
        self.csrf = ""

    def setup(self, link: str, password: str) -> str:
        """The one-time console setup link -> password -> TOTP; returns the secret."""
        token = link.split("t=", 1)[1].strip()
        r = self.c.post(f"{self.base}/setup?t={token}",
                        data={"step": "password", "password": password, "password2": password})
        m = re.search(r'id="totp-key">([A-Z2-7]+)<', r.text)
        assert m, r.text[:500]
        secret = m.group(1)
        r = self.c.post(f"{self.base}/setup?t={token}",
                        data={"step": "code", "code": pyotp.TOTP(secret).now()})
        assert "Console ready" in r.text, r.text[:400]
        return secret

    def login(self, password: str, secret: str) -> None:
        r = self.c.post(f"{self.base}/login",
                        data={"password": password, "code": pyotp.TOTP(secret).now()})
        assert r.status_code == 303, r.text[:300]
        self.csrf = _csrf(self.c.get(self.base + "/").text)

    def page(self) -> str:
        return self.c.get(self.base + "/").text

    def invite(self, note: str, uses: int = 1) -> str:
        r = self.c.post(f"{self.base}/invites", data={"csrf": self.csrf, "note": note,
                                                     "uses": str(uses), "days": "7"})
        m = re.search(r"new=([A-Z0-9-]+)", r.headers.get("location", ""))
        assert m, (r.status_code, r.text[:300])
        return m.group(1)

    def act(self, tenant: str, action: str, **extra: str) -> httpx.Response:
        return self.c.post(f"{self.base}/tenants/{tenant}",
                           data={"csrf": self.csrf, "action": action, **extra})

    def purge(self, entry: str) -> httpx.Response:
        return self.c.post(f"{self.base}/trash/purge",
                           data={"csrf": self.csrf, "id": entry, "confirm": entry})


def signup(c: httpx.Client, site_host: str, code: str, name: str,
           budget: float = 900) -> dict[str, Any]:
    """Invite -> name -> wait for the provisioning page -> the owner setup link."""
    base = f"https://{site_host}"
    r = c.post(f"{base}/join", data={"code": code})
    assert r.status_code == 303, r.text[:400]
    r = c.post(f"{base}/join/name", data={"name": name})
    assert r.status_code == 303, r.text[:600]
    deadline = time.monotonic() + budget
    steps: list[Any] = []
    while time.monotonic() < deadline:
        j = c.get(f"{base}/join/status.json").json()
        steps = j.get("steps") or steps
        if j.get("status") not in ("provisioning", None):
            break
        time.sleep(3)
    page = c.get(f"{base}/join/status").text
    m = re.search(r'href="(https://[^"]+/_cloud/welcome/#t=[^"]+)"', page)
    return {"status": j.get("status"), "error": j.get("error"), "steps": steps,
            "link": m.group(1) if m else "", "page": page}


def owner_setup(c: httpx.Client, link: str, password: str) -> dict[str, Any]:
    """The welcome page's calls (same origin as /setup/api on the tenant's server)."""
    base, token = link.split("/_cloud/welcome/#t=")
    assert c.get(f"{base}/_cloud/welcome/").status_code == 200
    h = {"Authorization": f"Bearer {token}"}

    def call(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = (c.get(f"{base}/setup/api/{path}", headers=h) if body is None else
             c.post(f"{base}/setup/api/{path}", headers=h, json=body))
        assert r.status_code == 200, (path, r.status_code, r.text[:300])
        return dict(r.json())

    st = call("status")
    assert st["owner_exists"] is False
    phrase = call("owner", {"password": password})["recovery_phrase"]
    totp = call("totp", {})
    ok = call("totp/confirm", {"code": pyotp.TOTP(totp["secret"]).now()})
    assert ok["ok"], ok
    call("statistics", {"enabled": True})
    call("backup", {"kind": "none", "settings": {}, "secrets": {}})
    used = c.get(f"{base}/setup/api/status", headers=h)
    return {"totp_secret": totp["secret"], "phrase_words": len(str(phrase).split()),
            "token_used_up": used.status_code == 401 or used.json().get("backup") == "none"}


def _rpc(resp: httpx.Response) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return dict(json.loads(line[5:]))
        raise AssertionError(resp.text[:300])
    return dict(resp.json())


def mcp_call(c: httpx.Client, url: str, bearer: str) -> dict[str, Any]:
    """initialize -> tools/list -> tools/call overview over the front proxy."""
    hdr = {"Authorization": f"Bearer {bearer}", "Accept": "application/json, text/event-stream"}
    r = c.post(url, headers=hdr, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "cloud-e2e", "version": "0"}}})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    init = _rpc(r).get("result") or {}
    if r.headers.get("mcp-session-id"):
        hdr["Mcp-Session-Id"] = r.headers["mcp-session-id"]
    c.post(url, headers=hdr, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools = [t["name"] for t in (_rpc(c.post(url, headers=hdr, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list"})).get("result") or {}).get("tools")
        or []]
    r = c.post(url, headers=hdr, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": "overview", "arguments": {}}})
    res = _rpc(r).get("result") or {}
    text = "\n".join(x.get("text", "") for x in res.get("content") or [])
    return {"server": (init.get("serverInfo") or {}).get("name"), "tools": tools,
            "overview_error": bool(res.get("isError")), "overview_chars": len(text)}
