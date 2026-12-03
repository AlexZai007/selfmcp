"""Resolving forward proxy for egress ``allow`` runners (ARCH §4.8, ADR 0020 #7).

Accepts ``CONNECT host:port`` (any TLS or raw stream) and absolute-form plain HTTP
(``GET http://host/...``). The runner has no DNS; this proxy resolves the name itself, so a
runner can only reach names on its own list. The client is identified by its source address
(each runner sits alone on its own subnet with this proxy).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
import sys
import time
from urllib.parse import urlsplit

from selfmcp_egress_proxy.policy import PolicyFile, normalize_host

HEAD_MAX = 16 * 1024
IDLE_TIMEOUT_S = 600.0
CONNECT_TIMEOUT_S = 10.0
MAX_CONNECTIONS = 256


class Denied(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def log(**kw: object) -> None:
    sys.stderr.write(" ".join(f"{k}={v}" for k, v in kw.items()) + "\n")


class EgressProxy:
    def __init__(self, policy: PolicyFile, resolver: object | None = None) -> None:
        self.policy = policy
        self.sem = asyncio.Semaphore(MAX_CONNECTIONS)
        self.stats = {"allowed": 0, "denied": 0}

    async def resolve(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return [str(i[4][0]) for i in infos]

    async def open_upstream(self, peer: str, host: str, port: int) -> tuple[
            asyncio.StreamReader, asyncio.StreamWriter, str]:
        pol = self.policy.current()
        rule = pol.rule_for(peer)
        if rule is None:
            raise Denied(403, "unknown source")
        if not pol.host_allowed(rule, host, port):
            raise Denied(403, f"host not allowed for {rule.instance}")
        try:
            addrs = await self.resolve(host, port)
        except OSError:
            raise Denied(502, "name does not resolve") from None
        allowed = [a for a in addrs if pol.address_allowed(ipaddress.ip_address(a))]
        if not allowed:
            raise Denied(403, "name resolves to a blocked address")
        last: Exception | None = None
        for a in allowed:
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(a, port), CONNECT_TIMEOUT_S)
                return r, w, rule.instance
            except (OSError, TimeoutError) as exc:
                last = exc
        raise Denied(502, f"connect failed: {type(last).__name__}")

    async def handle(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        peer = str(cw.get_extra_info("peername", ("?", 0))[0])
        async with self.sem:
            host, port, method = "?", 0, "?"
            try:
                try:
                    head = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), 30)
                except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, TimeoutError):
                    raise Denied(400, "bad request head") from None
                if len(head) > HEAD_MAX:
                    raise Denied(431, "head too large")
                lines = head.decode("latin-1").split("\r\n")
                parts = lines[0].split(" ")
                if len(parts) != 3:
                    raise Denied(400, "bad request line")
                method, target, version = parts
                if method == "CONNECT":
                    host, _, p = target.rpartition(":")
                    port = int(p) if p.isdigit() else 0
                    host = normalize_host(host.strip("[]"))
                    ur, uw, inst = await self.open_upstream(peer, host, port)
                    cw.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    url = urlsplit(target)
                    if url.scheme != "http" or not url.hostname:
                        raise Denied(400, "absolute http:// URL or CONNECT required")
                    host, port = normalize_host(url.hostname), url.port or 80
                    ur, uw, inst = await self.open_upstream(peer, host, port)
                    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                    kept = [ln for ln in lines[1:] if ln and not ln.lower().startswith(
                        ("proxy-", "connection:", "keep-alive:"))]
                    new_head = "\r\n".join([f"{method} {path} {version}", *kept,
                                            "Connection: close"]) + "\r\n\r\n"
                    uw.write(new_head.encode("latin-1"))
                self.stats["allowed"] += 1
                log(decision="allow", instance=inst, host=host, port=port, method=method)
                await self.splice(cr, cw, ur, uw)
            except Denied as d:
                self.stats["denied"] += 1
                log(decision="deny", peer=peer, host=host, port=port, reason=d.reason)
                with contextlib.suppress(Exception):
                    cw.write(f"HTTP/1.1 {d.status} Denied\r\nContent-Length: 0\r\n"
                             f"Connection: close\r\nX-SelfMCP-Egress: {d.reason}\r\n\r\n"
                             .encode("latin-1"))
                    await cw.drain()
            except (ConnectionError, ValueError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    cw.close()

    async def splice(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter,
                     ur: asyncio.StreamReader, uw: asyncio.StreamWriter) -> None:
        last = [time.monotonic()]

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await r.read(65536)
                    if not data:
                        break
                    last[0] = time.monotonic()
                    w.write(data)
                    await w.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    if w.can_write_eof():
                        w.write_eof()

        tasks = [asyncio.create_task(pipe(cr, uw)), asyncio.create_task(pipe(ur, cw))]
        try:
            while not all(t.done() for t in tasks):
                await asyncio.wait(tasks, timeout=30)
                if time.monotonic() - last[0] > IDLE_TIMEOUT_S:
                    break
        finally:
            for t in tasks:
                t.cancel()
            with contextlib.suppress(Exception):
                uw.close()


async def serve(policy_path: str, host: str, port: int) -> None:
    proxy = EgressProxy(PolicyFile(policy_path))
    server = await asyncio.start_server(proxy.handle, host, port, limit=HEAD_MAX * 2)
    log(event="listening", host=host, port=port)
    async with server:
        await server.serve_forever()


def main() -> None:
    policy = os.environ.get("SELFMCP_EGRESS_POLICY", "/run/egress/policy.json")
    listen = os.environ.get("SELFMCP_EGRESS_LISTEN", "0.0.0.0:3128")
    host, _, port = listen.rpartition(":")
    asyncio.run(serve(policy, host, int(port)))
