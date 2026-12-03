"""HTTPS probe that runs INSIDE the app image on the fake VPS test network, so the site
name resolves like on the internet and TLS is verified against pebble's live root.

Prints one JSON object. Never prints the token. Usage (see tests/fake_vps/harness.py):
  python probe.py --site selfmcp.test --minica /probe/minica.pem [--query-marker X]
      [--note-path e2e/x.md --fixture-ns fixture] | [--get-once /path?q]
  env PROBE_TOKEN=<static token> enables the MCP client round trip.
  env PROBE_STEPS=<JSON list> (with PROBE_TOKEN): only run these MCP steps, e.g.
      [{"op": "search", "query": "echo", "upstream": "echo"},
       {"op": "call", "suffix": "echo", "upstream": "echo", "arguments": {...}}]
  env PROBE_SETUP=<JSON> drives a connector setup page as the owner:
      {"instance": "u_x", "password": ..., "totp_secret": ..., "secrets": {...},
       "answers": [{"phone": ...}, {"code": ...}]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import sys
import time
from typing import Any

import httpx2


async def pebble_root(minica: str) -> str:
    ctx = ssl.create_default_context(cafile=minica)
    async with httpx2.AsyncClient(verify=ctx, timeout=10) as client:
        resp = await client.get("https://pebble:15000/roots/0")
        resp.raise_for_status()
        return resp.text


async def wait_healthz(client: httpx2.AsyncClient, base: str, budget: float) -> dict[str, Any]:
    deadline = time.monotonic() + budget
    last = ""
    while time.monotonic() < deadline:
        try:
            resp = await client.get(f"{base}/healthz")
            return {"status": resp.status_code, "body": resp.json()}
        except Exception as exc:  # cert not issued yet, Caddy still starting
            last = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(2)
    return {"status": None, "error": last[-400:]}


async def mcp_round_trip(base: str, ctx: ssl.SSLContext, token: str, note_path: str,
                         fixture_ns: str) -> dict[str, Any]:
    """Modern client: server/discover, tools/list, notes_write, the fixture's echo through
    search_tools + call_tool. Then a legacy (initialize) client lists tools too."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    out: dict[str, Any] = {}

    def http() -> httpx2.AsyncClient:
        return httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, verify=ctx,
                                  timeout=httpx2.Timeout(30, read=120))

    async with http() as h, Client(streamable_http_client(f"{base}/mcp", http_client=h),
                                   mode="auto") as client:
        out["protocol_version"] = client.protocol_version
        out["discover_ok"] = client.session.discover_result is not None
        info = client.server_info
        out["server_name"] = info.name if info else None
        out["tools"] = [t.name for t in (await client.list_tools()).tools]
        if note_path:
            res = await client.call_tool("call_tool", {
                "name": "notes_write",
                "arguments": {"path": note_path, "content": "written by the fake VPS e2e\n"}})
            out["notes_write"] = _outcome(res)
        if fixture_ns:
            res = await client.call_tool("search_tools", {"query": "echo text back",
                                                          "upstream": fixture_ns})
            found = [t.get("name", "") for t in (_structured(res).get("tools") or [])]
            out["fixture_search"] = found
            echo = next((n for n in found if n.endswith("echo")), None)
            if echo:
                res = await client.call_tool("call_tool", {"name": echo,
                                                           "arguments": {"text": "ping"}})
                out["echo"] = {"name": echo, **_outcome(res)}
    async with http() as h, Client(streamable_http_client(f"{base}/mcp", http_client=h),
                                   mode="legacy") as legacy:
        out["legacy_protocol_version"] = legacy.protocol_version
        out["legacy_tools"] = len((await legacy.list_tools()).tools)
    return out


async def mcp_steps(base: str, ctx: ssl.SSLContext, token: str,
                    steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """search_tools / call_tool through the real front, gateway and connector hub."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    out: list[dict[str, Any]] = []
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, verify=ctx,
                                  timeout=httpx2.Timeout(30, read=180)) as h, \
            Client(streamable_http_client(f"{base}/mcp", http_client=h), mode="auto") as c:
        found: dict[str, list[str]] = {}
        for st in steps:
            if st["op"] == "search":
                args = {"query": st["query"]}
                if st.get("upstream"):
                    args["upstream"] = st["upstream"]
                res = await c.call_tool("search_tools", args)
                names = [t.get("name", "") for t in (_structured(res).get("tools") or [])]
                found[st.get("upstream", "")] = names
                out.append({"op": "search", "names": names, **_outcome(res)})
            elif st["op"] == "call":
                name = st.get("name")
                if not name:
                    pool = found.get(st.get("upstream", ""), [])
                    name = next((n for n in pool if n.endswith(st["suffix"])), None)
                if not name:
                    out.append({"op": "call", "error": "tool not found in search"})
                    continue
                res = await c.call_tool("call_tool", {"name": name,
                                                      "arguments": st.get("arguments", {})})
                out.append({"op": "call", "name": name, **_outcome(res)})
    return out


async def setup_page(base: str, ctx: ssl.SSLContext, spec: dict[str, Any]) -> dict[str, Any]:
    """Owner walk through ``/c/<instance>/setup``: sign-in (password + TOTP), the config
    form (secret slots), then each step's answers. Returns the view seen at each stage."""
    import re

    import pyotp

    iid = spec["instance"]
    page = f"{base}/c/{iid}/setup"
    hdr = {"Origin": base, "Sec-Fetch-Site": "same-origin"}
    views: list[str] = []

    def view(html: str) -> str:
        if 'name="totp"' in html:
            return "login"
        if 'value="config"' in html:
            return "config"
        if 'value="step"' in html:
            return "step:" + ",".join(re.findall(r'name="ans\.([a-z_]+)"', html))
        if "Setup is finished" in html:
            return "done"
        return "other"

    async with httpx2.AsyncClient(verify=ctx, timeout=60, follow_redirects=False) as c:
        r = await c.post(f"{page}/login", headers=hdr, data={
            "password": spec["password"], "totp": pyotp.TOTP(spec["totp_secret"]).now()})
        if r.status_code != 303:
            return {"error": f"login {r.status_code}", "body": r.text[-600:]}
        html = (await c.get(page)).text
        views.append(view(html))
        csrf = (re.findall(r'name="csrf" value="([^"]+)"', html) or [""])[0]
        if views[-1] == "config":
            data = {"action": "config", "csrf": csrf}
            data.update({f"secret.{k}": v for k, v in (spec.get("secrets") or {}).items()})
            data.update({f"cfg.{k}": v for k, v in (spec.get("config") or {}).items()})
            r = await c.post(page, headers=hdr, data=data)
            html = (await c.get(page)).text
            views.append(view(html))
        for ans in spec.get("answers") or []:
            data = {"action": "step", "csrf": csrf}
            data.update({f"ans.{k}": v for k, v in ans.items()})
            r = await c.post(page, headers=hdr, data=data)
            html = (await c.get(page)).text
            views.append(view(html))
    body = re.sub(r"<style>.*?</style>", " ", html, flags=re.S)
    return {"views": views, "last": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))[-600:]}


def _outcome(result: Any) -> dict[str, Any]:
    return {"is_error": bool(getattr(result, "is_error", False)), "text": _text(result)[:400],
            "structured": _structured(result)}


def _structured(result: Any) -> dict[str, Any]:
    data = getattr(result, "structured_content", None)
    return dict(data) if isinstance(data, dict) else {}


def _describe(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def _text(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", []) or []:
        parts.append(getattr(block, "text", "") or "")
    return "\n".join(parts)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True)
    ap.add_argument("--minica", required=True)
    ap.add_argument("--query-marker", default="")
    ap.add_argument("--budget", type=float, default=180)
    ap.add_argument("--note-path", default="")
    ap.add_argument("--fixture-ns", default="")
    ap.add_argument("--get-once", default="", help="only GET this path once, print status")
    args = ap.parse_args()
    base = f"https://{args.site}"
    result: dict[str, Any] = {}
    root = await pebble_root(args.minica)
    ctx = ssl.create_default_context(cadata=root)
    if args.get_once:
        async with httpx2.AsyncClient(verify=ctx, timeout=20) as client:
            resp = await client.get(f"{base}{args.get_once}")
        print(json.dumps({"status": resp.status_code}))
        return 0
    async with httpx2.AsyncClient(verify=ctx, timeout=10) as client:
        result["healthz"] = await wait_healthz(client, base, args.budget)
        if args.query_marker:
            resp = await client.get(f"{base}/healthz?probe={args.query_marker}")
            result["healthz_query_status"] = resp.status_code
        resp = await client.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1,
                                                      "method": "ping"},
                                 headers={"Accept": "application/json, text/event-stream"})
        result["mcp_unauthenticated"] = {"status": resp.status_code,
                                         "www_authenticate":
                                             resp.headers.get("www-authenticate", "")[:200]}
    async with httpx2.AsyncClient(timeout=10) as plain:
        resp = await plain.get(f"http://{args.site}/healthz")
        result["http_redirect"] = {"status": resp.status_code,
                                   "location": resp.headers.get("location", "")}
    async with httpx2.AsyncClient(timeout=10) as untrusted:
        try:
            await untrusted.get(f"{base}/healthz")
            result["untrusted_ca_rejected"] = False
        except Exception:
            result["untrusted_ca_rejected"] = True
    token = os.environ.get("PROBE_TOKEN", "")
    if os.environ.get("PROBE_SETUP"):
        result["setup"] = await setup_page(base, ctx, json.loads(os.environ["PROBE_SETUP"]))
    if token and os.environ.get("PROBE_STEPS"):
        try:
            result["steps"] = await mcp_steps(base, ctx, token,
                                              json.loads(os.environ["PROBE_STEPS"]))
        except Exception as exc:
            result["steps"] = [{"error": _describe(exc)[:1200]}]
    elif token:
        try:
            result["mcp"] = await mcp_round_trip(base, ctx, token, args.note_path,
                                                 args.fixture_ns)
        except Exception as exc:
            result["mcp"] = {"error": _describe(exc)[:1200]}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
