"""Server-side request forgery (SSRF) guard for remote connectors (ADR 0033).

The app connects to a remote connector's URL itself, from the core network where postgres
and the orchestrator live, so two checks run there:

- ``check_remote_url``: the URL *after* ``{config.x}`` templates are filled must be https,
  without credentials or a fragment, and its host must be a public name
  (``netdeny.host_problem``) or a public IP literal (``netdeny.address_denied``). The
  manifest parser can only check the template text.
- ``PinnedTransport``: every request resolves the host once, refuses it when any address is
  on the shared deny list (names like ``169.254.169.254.nip.io``), and connects to the
  pinned address. Host header and TLS SNI keep the name, so the certificate still has to
  match the name. Proxies from the environment are never used.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import SplitResult, urlsplit

import httpx2

from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_core.netdeny import address_denied, host_problem, parse_address

Resolver = Callable[[str, int], Awaitable[list[str]]]


class RemoteHostDenied(ConnectorError):
    """The remote connector URL points at a local, private or internal address."""


def check_remote_url(url: str) -> SplitResult:
    try:
        u = urlsplit(url)
        port = u.port or 443
    except ValueError as exc:
        raise RemoteHostDenied("remote url is not a valid URL") from exc
    host = (u.hostname or "").lower().rstrip(".")
    if u.scheme != "https" or not host:
        raise RemoteHostDenied("remote url must be https")
    if u.username is not None or u.password is not None or u.fragment:
        raise RemoteHostDenied("remote url must not carry credentials or a fragment")
    if not 0 < port < 65536:
        raise RemoteHostDenied("remote url has a bad port")
    if parse_address(host) is not None:
        if address_denied(host):
            raise RemoteHostDenied(f"remote host '{host}' is not a public address")
    elif problem := host_problem(host):
        raise RemoteHostDenied(f"remote host '{host}' is not allowed: {problem}")
    return u


async def system_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in out:
            out.append(ip)
    return out


class PinnedTransport(httpx2.AsyncBaseTransport):
    """Resolve once per request, deny internal addresses, connect to the pinned IP."""

    def __init__(self, *, resolver: Resolver = system_resolve,
                 allow_ip: Callable[[str], bool] = lambda ip: not address_denied(ip),
                 inner: httpx2.AsyncBaseTransport | None = None) -> None:
        self.resolver = resolver
        self.allow_ip = allow_ip
        self.inner = inner or httpx2.AsyncHTTPTransport(trust_env=False)

    async def pin(self, host: str, port: int) -> str:
        literal = host.strip("[]")
        if parse_address(literal) is not None:
            ips = [literal]
        else:
            try:
                ips = await self.resolver(host, port)
            except OSError as exc:
                raise RemoteHostDenied(f"cannot resolve remote host '{host}'") from exc
        if not ips:
            raise RemoteHostDenied(f"cannot resolve remote host '{host}'")
        if any(not self.allow_ip(ip) for ip in ips):
            raise RemoteHostDenied(f"remote host '{host}' resolves to a non-public address")
        return ips[0]

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = request.url
        check_remote_url(str(url))
        host = url.host
        ip = await self.pin(host, url.port or 443)
        request.url = url.copy_with(host=ip)
        request.extensions = {**request.extensions, "sni_hostname": host}
        if "host" not in request.headers:
            request.headers["Host"] = host if url.port in (None, 443) else f"{host}:{url.port}"
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()
