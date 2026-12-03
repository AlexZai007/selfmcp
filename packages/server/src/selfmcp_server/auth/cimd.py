"""Client ID Metadata Document fetcher with an SSRF guard (ARCH §5.1, S13).

Rules: https only, no userinfo/fragment, non-root path; host is not a single-label name
(Docker service names) or on the deny list; DNS is resolved **once**, every address must
be public per the shared deny list ``selfmcp_core.netdeny`` (RFC 1918, CGNAT, loopback,
link-local, ULA, multicast, ``0.0.0.0``, 6to4, Teredo; IPv4-mapped and NAT64 judged by the
IPv4 they embed); the connection goes to the pinned IP (SNI and Host keep
the name, so TLS still verifies the name); no redirects; 5 s; 64 KB.

M1 runs this in-process; ARCH §5.1 moves it behind an egress-only helper later.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx

from selfmcp_core.netdeny import INTERNAL_SUFFIXES, address_denied
from selfmcp_server.auth.config import AuthConfig
from selfmcp_server.auth.redirects import valid_redirect_uri

Resolver = Callable[[str, int], Awaitable[list[str]]]



class CimdError(Exception):
    pass


async def system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in out:
            out.append(ip)
    return out


def is_public_ip(ip: str) -> bool:
    """The shared deny list (``selfmcp_core.netdeny``), as used by the egress proxy and
    the orchestrator."""
    return not address_denied(ip)


def is_cimd_client_id(client_id: str) -> bool:
    return client_id.startswith("https://")


class CimdFetcher:
    def __init__(self, config: AuthConfig, *, resolver: Resolver = system_resolve,
                 transport: httpx.AsyncBaseTransport | None = None,
                 allow_ip: Callable[[str], bool] = is_public_ip) -> None:
        self.config = config
        self.resolver = resolver
        self.transport = transport
        self.allow_ip = allow_ip

    def check_url(self, url: str) -> SplitResult:
        try:
            u = urlsplit(url)
            port = u.port or 443
        except ValueError as exc:
            raise CimdError("client_id is not a valid URL") from exc
        host = (u.hostname or "").lower().rstrip(".")
        if u.scheme != "https" or not host:
            raise CimdError("client_id URL must be https")
        if u.username is not None or u.password is not None or u.fragment:
            raise CimdError("client_id URL must not carry credentials or a fragment")
        if u.path in ("", "/"):
            raise CimdError("client_id URL must have a path")
        if not 0 < port < 65536:
            raise CimdError("bad port")
        try:
            ipaddress.ip_address(host.strip("[]"))
            is_ip = True
        except ValueError:
            is_ip = False
        if not is_ip and ("." not in host or host in self.config.cimd_denied_hosts
                          or host == "localhost" or host.endswith(INTERNAL_SUFFIXES)):
            raise CimdError(f"client_id host '{host}' is not allowed")
        return u

    async def _pin(self, host: str, port: int) -> str:
        literal = host.strip("[]")
        try:
            ipaddress.ip_address(literal)
            ips = [literal]
        except ValueError:
            try:
                ips = await self.resolver(host, port)
            except OSError as exc:
                raise CimdError(f"cannot resolve '{host}'") from exc
        if not ips:
            raise CimdError(f"cannot resolve '{host}'")
        bad = [ip for ip in ips if not self.allow_ip(ip)]
        if bad:
            raise CimdError(f"client_id host '{host}' resolves to a non-public address")
        return ips[0]

    async def fetch(self, url: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(self.config.cimd_timeout_s):
                return await self._fetch(url)
        except TimeoutError as exc:
            raise CimdError("client metadata fetch timed out") from exc

    async def _fetch(self, url: str) -> dict[str, Any]:
        u = self.check_url(url)
        host = (u.hostname or "").lower().rstrip(".")
        port = u.port or 443
        ip = await self._pin(host, port)
        ip_host = f"[{ip}]" if ":" in ip else ip
        target = f"https://{ip_host}:{port}{u.path}" + (f"?{u.query}" if u.query else "")
        host_header = host if port == 443 else f"{host}:{port}"
        limit = self.config.cimd_max_bytes
        async with httpx.AsyncClient(transport=self.transport, follow_redirects=False,
                                     timeout=self.config.cimd_timeout_s, trust_env=False) as hc:
            req = hc.build_request("GET", target, headers={
                "Host": host_header, "Accept": "application/json"},
                extensions={"sni_hostname": host})
            resp = await hc.send(req, stream=True)
            try:
                if resp.status_code != 200:
                    raise CimdError(f"client metadata fetch returned HTTP {resp.status_code}")
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise CimdError("client metadata document is too large")
            finally:
                await resp.aclose()
        try:
            doc = json.loads(bytes(body))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CimdError("client metadata document is not JSON") from exc
        return validate_document(url, doc)


def validate_document(url: str, doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise CimdError("client metadata document must be a JSON object")
    if doc.get("client_id") != url:
        raise CimdError("client_id in the document does not match its URL")
    uris = doc.get("redirect_uris")
    if (not isinstance(uris, list) or not uris
            or not all(isinstance(r, str) and valid_redirect_uri(r) for r in uris)):
        raise CimdError("redirect_uris must be a non-empty list of https or loopback URIs")
    method = doc.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise CimdError("only public clients (token_endpoint_auth_method=none) are supported")
    name = doc.get("client_name")
    if name is not None and (not isinstance(name, str) or len(name) > 200):
        raise CimdError("client_name must be a short string")
    return doc
