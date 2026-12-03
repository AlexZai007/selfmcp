"""Network helpers: verified TLS and the egress-proxy tunnel.

With egress ``allow`` a runner has no DNS; host-name entries such as
``{config.imap_host}`` are reachable only through the egress proxy given in
``HTTPS_PROXY`` (ARCH §4.8). IMAP and SMTP are not HTTP, so the connector opens an
HTTP ``CONNECT`` tunnel itself and runs TLS inside it, verifying the mail server's
certificate against its real host name. Without a proxy it connects directly.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import ssl
from urllib.parse import urlsplit

MAX_PROXY_HEADER = 8192


class TunnelError(OSError):
    pass


def tls_context() -> ssl.SSLContext:
    """Default verified context (system CAs, or ``SSL_CERT_FILE``). Never unverified."""
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def proxy_for(host: str, env: dict[str, str] | None = None) -> tuple[str, int] | None:
    env = dict(os.environ) if env is None else env
    url = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
    if not url:
        return None
    no_proxy = (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",")
    for entry in (e.strip().lower() for e in no_proxy):
        if entry and (host == entry.lstrip(".") or host.endswith("." + entry.lstrip("."))):
            return None
    parts = urlsplit(url if "://" in url else "http://" + url)
    if parts.scheme != "http" or not parts.hostname:
        raise TunnelError("HTTPS_PROXY must be an http:// proxy URL")
    return parts.hostname, parts.port or 3128


def _connect_tunnel(proxy: tuple[str, int], host: str, port: int, timeout: float) -> socket.socket:
    try:
        ipaddress.ip_address(host)
        target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    except ValueError:
        target = f"{host}:{port}"
    sock = socket.create_connection(proxy, timeout=timeout)
    try:
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            # read byte-wise so nothing after the header is consumed from the tunnel
            chunk = sock.recv(1)
            if not chunk:
                raise TunnelError("proxy closed the connection")
            buf += chunk
            if len(buf) > MAX_PROXY_HEADER:
                raise TunnelError("proxy answer too long")
        status = buf.split(b"\r\n", 1)[0].split()
        if len(status) < 2 or status[1] != b"200":
            why = b" ".join(status[1:3]).decode(errors="replace")
            raise TunnelError(f"proxy refused {host}:{port} ({why})")
        sock.settimeout(None)
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


async def open_socket(host: str, port: int, *, timeout: float,  # noqa: ASYNC109
                      env: dict[str, str] | None = None) -> socket.socket | None:
    """A connected socket through the egress proxy, or ``None`` to connect directly."""
    proxy = proxy_for(host, env)
    if proxy is None:
        return None
    return await asyncio.wait_for(
        asyncio.to_thread(_connect_tunnel, proxy, host, port, timeout), timeout)
