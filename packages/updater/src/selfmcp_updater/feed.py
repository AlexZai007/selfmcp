"""Where signed releases come from (``contracts.updater.ReleaseFeed``).

``HttpReleaseFeed``: ``<base>/<channel>/release.json`` and ``release.json.minisig`` over
HTTPS, size-capped while reading, no redirects to another host. ``DirReleaseFeed``: the
same layout on disk (an offline mirror, and the e2e bed). ``OciReleaseFeed``: a tiny
image per channel, ``<repo>:<channel>`` holding ``/release.json`` and
``/release.json.minisig`` (ADR 0106), pulled anonymously with the host's Docker like every
release image, so a public registry is the only thing a server needs. None trusts what it
serves: the driver verifies the signature before parsing.
"""

from __future__ import annotations

import io
import re
import tarfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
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


# ``registry[:port]/path`` without a tag or digest: the channel is the tag
OCI_REPO_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$")
DockerExec = Callable[..., Awaitable[Any]]  # Compose.docker_cmd: (*args, check=, limit_s=)


class OciReleaseFeed:
    """``oci://<repo>``: ``docker pull <repo>:<channel>``, copy the two files out of a
    created (never started) container, remove it and the image it replaced."""

    def __init__(self, repo: str, docker: DockerExec) -> None:
        if not OCI_REPO_RE.fullmatch(repo):
            raise ValueError("oci:// feed must name a repository without a tag")
        self.repo = repo
        self.docker = docker

    async def _id(self, ref: str) -> str:
        res = await self.docker("image", "inspect", "-f", "{{.Id}}", ref, check=False,
                                limit_s=60)
        return res.out.decode().strip() if res.code == 0 else ""

    async def fetch(self, channel: Channel) -> tuple[bytes, str]:
        ref = f"{self.repo}:{channel}"
        old = await self._id(ref)
        pulled = await self.docker("pull", "-q", ref, check=False, limit_s=300)
        if pulled.code != 0:
            raise FeedError(f"release feed unreachable: pull {channel} exited {pulled.code}")
        new = await self._id(ref)
        if old and new and old != new:  # the previous feed image, now untagged
            await self.docker("image", "rm", old, check=False, limit_s=60)
        made = await self.docker("create", ref, "/nonexistent", check=False, limit_s=60)
        if made.code != 0:
            raise FeedError(f"release feed image for {channel} is unusable")
        cid = made.out.decode().strip()
        try:
            raw = await self._file(cid, RELEASE_NAME, MAX_RELEASE_BYTES)
            sig = await self._file(cid, SIGNATURE_NAME, MAX_SIGNATURE_BYTES)
        finally:
            await self.docker("rm", "-f", cid, check=False, limit_s=60)
        return raw, sig.decode("utf-8", "replace")

    async def _file(self, cid: str, name: str, cap: int) -> bytes:
        res = await self.docker("cp", f"{cid}:/{name}", "-", check=False, limit_s=60)
        if res.code != 0:
            raise FeedError(f"release feed image has no {name}")
        return read_single_member(res.out, name, cap)


def read_single_member(tar_bytes: bytes, name: str, cap: int) -> bytes:
    """The regular file ``name`` from the tar ``docker cp ... -`` writes, size-capped."""
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            m = tf.next()
            if m is None or not m.isfile() or m.name.lstrip("./") != name:
                raise FeedError(f"release feed {name} is not a regular file")
            if m.size > cap:
                raise FeedError("release files are too large")
            fh = tf.extractfile(m)
            return fh.read() if fh is not None else b""
    except tarfile.TarError as exc:
        raise FeedError(f"release feed {name} is unreadable") from exc


def feed_from_url(url: str, docker: DockerExec | None = None
                  ) -> HttpReleaseFeed | DirReleaseFeed | OciReleaseFeed:
    """``https://...``, ``file:///path`` or ``oci://registry/repo``
    (``SELFMCP_UPDATER_FEED``); ``oci://`` needs the stack's docker runner."""
    if url.startswith("file://"):
        return DirReleaseFeed(url[len("file://"):])
    if url.startswith("oci://"):
        if docker is None:
            raise ValueError("an oci:// feed needs docker")
        return OciReleaseFeed(url[len("oci://"):], docker)
    return HttpReleaseFeed(url)

