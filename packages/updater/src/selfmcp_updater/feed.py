"""Where signed releases come from (``contracts.updater.ReleaseFeed``).

``HttpReleaseFeed``: ``<base>/<channel>/release.json`` and ``release.json.minisig`` over
HTTPS, size-capped while reading, no redirects to another host. ``DirReleaseFeed``: the
same layout on disk (an offline mirror, and the e2e bed). Neither trusts what it serves:
the driver verifies the signature before parsing.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import httpx

from selfmcp_core.contracts.releases import MAX_RELEASE_BYTES, MAX_SIGNATURE_BYTES, Channel

RELEASE_NAME = "release.json"
SIGNATURE_NAME = "release.json.minisig"


class FeedError(ConnectionError):
    """The feed could not be read (environmental: retried at the next check)."""


class HttpReleaseFeed:
    def __init__(self, base_url: str, *, timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        parts = urlsplit(base_url)
        if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("the release feed must be https (loopback http for tests)")
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.transport = transport

    async def _get(self, client: httpx.AsyncClient, url: str, cap: int) -> bytes:
        async with client.stream("GET", url) as r:
            if r.status_code != 200:
                raise FeedError(f"release feed answered {r.status_code}")
            out = bytearray()
            async for chunk in r.aiter_bytes():
                out += chunk
                if len(out) > cap:
                    raise FeedError("release feed sent too much data")
            return bytes(out)

    async def fetch(self, channel: Channel) -> tuple[bytes, str]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False,
                                         transport=self.transport) as c:
                raw = await self._get(c, f"{self.base}/{channel}/{RELEASE_NAME}",
                                      MAX_RELEASE_BYTES)
                sig = await self._get(c, f"{self.base}/{channel}/{SIGNATURE_NAME}",
                                      MAX_SIGNATURE_BYTES)
        except httpx.HTTPError as exc:
            raise FeedError(f"release feed unreachable: {type(exc).__name__}") from exc
        try:
            return raw, sig.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FeedError("signature is not text") from exc


class DirReleaseFeed:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    async def fetch(self, channel: Channel) -> tuple[bytes, str]:
        folder = self.root / channel
        try:
            raw = (folder / RELEASE_NAME).read_bytes()
            sig = (folder / SIGNATURE_NAME).read_bytes()
        except OSError as exc:
            raise FeedError(f"no release published on {channel}") from exc
        if len(raw) > MAX_RELEASE_BYTES or len(sig) > MAX_SIGNATURE_BYTES:
            raise FeedError("release files are too large")
        return raw, sig.decode("utf-8", "replace")


def feed_from_url(url: str) -> HttpReleaseFeed | DirReleaseFeed:
    """``https://...`` or ``file:///path`` (``SELFMCP_UPDATER_FEED``)."""
    if url.startswith("file://"):
        return DirReleaseFeed(url[len("file://"):])
    return HttpReleaseFeed(url)
