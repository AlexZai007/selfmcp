"""The signed release a cloud install deploys (ADR 0106, ADR 0103 note).

A prod install with no image settings reads the project's release feed, verifies
``release.json`` against the release key shipped with the installer, refuses an expired
or wrong-channel release, and turns the release's image digests into provisioning
settings: every image pinned by digest, the connector profile on, the updater pointed at
the same feed and initialised at that release (``steps.updater_init``).

This runs on the owner's computer, which may have no Docker: an ``oci://`` feed is read
with the registry HTTP API (anonymous bearer token, as ``docker pull`` does). The feed
image is ``FROM scratch`` with ``/release.json`` and ``/release.json.minisig``; the
blob's sha256 is checked against the manifest and the files against the signature, so
nothing the registry or a redirect host serves is trusted. ``https://`` and ``file://``
feeds use the updater's layout (``<base>/<channel>/release.json``).

The Ed25519 check uses ``cryptography`` (already present through asyncssh), the formats
and rules are ``selfmcp_core.contracts.releases``, shared with the updater.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from selfmcp_core.contracts.releases import (
    MAX_RELEASE_BYTES,
    MAX_SIGNATURE_BYTES,
    BadSignature,
    KeyRing,
    PublicKey,
    Release,
    ReleaseError,
    Signature,
    check_signed,
    global_message,
    parse_public_key,
    parse_signature,
    signed_digest,
)

Channel = Literal["stable", "alpha"]

# The project's published feed and the channel a fresh install follows (beta: alpha).
DEFAULT_FEED = "oci://ghcr.io/alexzai007/selfmcp-feed"
DEFAULT_CHANNEL: Channel = "alpha"
KEY_REL = Path("release-keys") / "release.pub"  # under the deploy bundle (wheel or deploy/)
RELEASE_NAME = "release.json"
SIGNATURE_NAME = "release.json.minisig"

# release.json image key -> ProvisionConfig image name
IMAGE_NAMES: Mapping[str, str] = {
    "app": "app", "vaultd": "vaultd", "updater": "updater", "backup": "backup",
    "postgres": "postgres", "caddy": "caddy", "orchestrator": "orchestrator",
    "runner-python": "runner_python", "runner-node": "runner_node",
    "egress-proxy": "egress_proxy"}
CONNECTOR_KEYS = ("runner-python", "egress-proxy")
# The full profile checked on the test VPS (ADR 0095), as `make vps-install` sets it.
FULL_MEM_LIMITS: Mapping[str, int] = {"app": 768, "worker": 384, "orchestrator": 256}

MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json")
MAX_MANIFEST_BYTES = 256 * 1024
MAX_LAYER_BYTES = 1024 * 1024
MAX_LAYERS = 8
OCI_REPO_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
HTTP_TIMEOUT = 30.0


class ReleaseUnavailable(ConnectionError):
    """The feed could not be read (network, registry): retry later."""


class ReleaseRejected(ValueError):
    """The feed answered with something this installer must not deploy."""


# ------------------------------------------------------------------ verification
class Ed25519Verifier:
    """``SignatureVerifier`` with ``cryptography`` (the updater's twin uses libsodium)."""

    def verify(self, payload: bytes, signature: str, key: PublicKey) -> Signature:
        sig = parse_signature(signature)
        if sig.key_id != key.key_id:
            raise BadSignature("release is signed by a key this installer does not trust")
        pk = Ed25519PublicKey.from_public_bytes(key.key)
        try:
            pk.verify(sig.signature, signed_digest(payload))
            pk.verify(sig.global_signature, global_message(sig))
        except InvalidSignature as e:
            raise BadSignature("release signature does not match") from e
        return sig


@dataclass(frozen=True)
class ResolvedRelease:
    feed: str
    channel: Channel
    raw: bytes
    signature: str
    key_text: str
    release: Release

    @property
    def label(self) -> str:
        return f"{self.release.version} (release {self.release.seq}, {self.channel})"

    def provision_settings(self) -> dict[str, Any]:
        """Defaults merged under explicit settings: images by digest, connectors when
        the runner images are published, the updater on this feed and release."""
        rel = self.release
        images = {IMAGE_NAMES[k]: {"ref": v} for k, v in rel.images.items()
                  if k in IMAGE_NAMES}
        connectors = all(k in rel.images for k in CONNECTOR_KEYS)
        if not connectors:
            for k in ("runner_python", "runner_node", "egress_proxy", "orchestrator"):
                images.pop(k, None)
        out: dict[str, Any] = {
            "images": images, "connectors": connectors, "updater_feed": self.feed,
            "healthz_timeout": 300, "tls_timeout": 300,
            "release": {"version": rel.version, "seq": rel.seq, "channel": self.channel,
                        "release_json": self.raw.decode("utf-8"),
                        "signature": self.signature, "key": self.key_text}}
        if connectors:
            out["mem_limits"] = dict(FULL_MEM_LIMITS)
        return out


def verify(raw: bytes, signature: str, key_text: str, *, channel: Channel,
           now: datetime | None = None) -> Release:
    """Signature first, then the parsed rules an install needs (not expired, the
    channel, an image for each required component)."""
    try:
        rel = check_signed(raw, signature, KeyRing(parse_public_key(key_text)),
                           Ed25519Verifier())
    except BadSignature as e:
        raise ReleaseRejected(f"the release is not signed by the SelfMCP release key ({e})"
                              ) from None
    except ReleaseError as e:
        raise ReleaseRejected(f"the release metadata is invalid ({e})") from None
    now = now or datetime.now(UTC)
    if now >= rel.expires_at:
        raise ReleaseRejected(
            f"the newest release ({rel.version}) has expired signatures (valid until "
            f"{rel.expires_at:%Y-%m-%d %H:%M} UTC); the project renews them every week")
    if channel == "stable" and rel.channel != "stable":
        raise ReleaseRejected("the feed offered an alpha release on the stable channel")
    return rel


# ------------------------------------------------------------------ fetching
Fetch = Callable[[str, Channel], Awaitable[tuple[bytes, str]]]


def _scheme(host: str) -> str:
    return "http" if (urlsplit(f"//{host}").hostname or "") in LOOPBACK else "https"


async def _read(resp: httpx.Response, cap: int, what: str) -> bytes:
    out = bytearray()
    async for chunk in resp.aiter_bytes():
        out += chunk
        if len(out) > cap:
            raise ReleaseRejected(f"the release feed sent too much data ({what})")
    return bytes(out)


_CHALLENGE_RE = re.compile(r'(\w+)="([^"]*)"')


class _Registry:
    """The few registry v2 calls an anonymous pull makes."""

    def __init__(self, client: httpx.AsyncClient, repo: str) -> None:
        host, _, self.path = repo.partition("/")
        self.base = f"{_scheme(host)}://{host}/v2/{self.path}"
        self.client = client
        self.token: str | None = None

    async def _login(self, challenge: str) -> None:
        if not challenge.lower().startswith("bearer "):
            raise ReleaseUnavailable("the registry asks for a login this installer cannot "
                                     "give (the feed must be public)")
        params = dict(_CHALLENGE_RE.findall(challenge))
        realm = params.pop("realm", "")
        if urlsplit(realm).scheme != "https" and urlsplit(realm).hostname not in LOOPBACK:
            raise ReleaseUnavailable("the registry's token service is not https")
        params.setdefault("scope", f"repository:{self.path}:pull")
        r = await self.client.get(f"{realm}?{urlencode(params)}")
        if r.status_code != 200:
            raise ReleaseUnavailable(f"the registry refused an anonymous pull token "
                                     f"(HTTP {r.status_code}; the feed must be public)")
        data = r.json()
        token = data.get("token") or data.get("access_token") if isinstance(data, dict) \
            else None
        if not isinstance(token, str) or not token:
            raise ReleaseUnavailable("the registry's token answer has no token")
        self.token = token

    async def get(self, kind: str, ref: str, *, accept: str | None, cap: int,
                  redirects: bool = False) -> bytes:
        url = f"{self.base}/{kind}/{ref}"
        for attempt in (1, 2):
            headers = {"Accept": accept} if accept else {}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            async with self.client.stream("GET", url, headers=headers,
                                          follow_redirects=redirects) as r:
                if r.status_code == 401 and attempt == 1:
                    await self._login(r.headers.get("www-authenticate", ""))
                    continue
                if r.status_code == 404:
                    raise ReleaseUnavailable(f"the feed has no {ref!r} ({kind[:-1]} not "
                                             "found)")
                if r.status_code != 200:
                    raise ReleaseUnavailable(f"the registry answered HTTP {r.status_code}")
                return await _read(r, cap, kind)
        raise ReleaseUnavailable("the registry refused the pull token")


def _json(body: bytes, what: str) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError:
        raise ReleaseRejected(f"the feed's {what} is not JSON") from None
    if not isinstance(data, dict):
        raise ReleaseRejected(f"the feed's {what} is not an object")
    return data


def _pick_manifest(index: dict[str, Any]) -> str:
    entries = [m for m in index.get("manifests") or [] if isinstance(m, dict)
               and DIGEST_RE.match(str(m.get("digest", "")))]
    if not entries:
        raise ReleaseRejected("the feed's image index lists no image")

    def rank(m: dict[str, Any]) -> int:
        p = m.get("platform") or {}
        if p.get("os") == "unknown":  # attestation manifests
            return 9
        return 0 if p.get("architecture") == "amd64" else 1

    return str(sorted(entries, key=rank)[0]["digest"])


def layer_files(blob: bytes) -> dict[str, bytes]:
    """``release.json`` and its signature from one layer (tar, gzip or not)."""
    if blob[:2] == b"\x1f\x8b":
        try:
            blob = gzip.decompress(blob)
        except (OSError, EOFError):
            raise ReleaseRejected("a feed layer is not valid gzip") from None
    out: dict[str, bytes] = {}
    caps = {RELEASE_NAME: MAX_RELEASE_BYTES, SIGNATURE_NAME: MAX_SIGNATURE_BYTES}
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as tf:
            for m in tf:
                name = m.name.removeprefix("./").lstrip("/")
                if name not in caps:
                    continue
                if not m.isfile() or m.size > caps[name]:
                    raise ReleaseRejected(f"the feed's {name} is not a small regular file")
                fh = tf.extractfile(m)
                out[name] = fh.read() if fh is not None else b""
    except tarfile.TarError:
        raise ReleaseRejected("a feed layer is not a tar archive") from None
    return out


async def fetch_oci(repo: str, channel: Channel, *,
                    transport: httpx.AsyncBaseTransport | None = None
                    ) -> tuple[bytes, str]:
    """``<repo>:<channel>`` from a registry: (release.json bytes, signature text)."""
    if not OCI_REPO_RE.fullmatch(repo):
        raise ReleaseRejected("an oci:// feed names a repository without a tag")
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, transport=transport) as client:
            reg = _Registry(client, repo)
            accept = ", ".join(MANIFEST_TYPES)
            body = await reg.get("manifests", channel, accept=accept,
                                 cap=MAX_MANIFEST_BYTES)
            doc = _json(body, "manifest")
            if "manifests" in doc:  # an index (buildx: one image per platform)
                body = await reg.get("manifests", _pick_manifest(doc), accept=accept,
                                     cap=MAX_MANIFEST_BYTES)
                doc = _json(body, "manifest")
            layers = [x for x in doc.get("layers") or [] if isinstance(x, dict)]
            if not layers or len(layers) > MAX_LAYERS:
                raise ReleaseRejected("the feed image has no usable layers")
            files: dict[str, bytes] = {}
            for layer in layers:
                digest = str(layer.get("digest", ""))
                if not DIGEST_RE.match(digest):
                    raise ReleaseRejected("a feed layer has no sha256 digest")
                blob = await reg.get("blobs", digest, accept=None, cap=MAX_LAYER_BYTES,
                                     redirects=True)
                if "sha256:" + hashlib.sha256(blob).hexdigest() != digest:
                    raise ReleaseRejected("a feed layer does not match its digest")
                files.update(layer_files(blob))
    except httpx.HTTPError as e:
        raise ReleaseUnavailable(f"{type(e).__name__} talking to "
                                 f"{repo.split('/', 1)[0]}") from None
    if RELEASE_NAME not in files or SIGNATURE_NAME not in files:
        raise ReleaseRejected("the feed image has no release.json and signature")
    return files[RELEASE_NAME], files[SIGNATURE_NAME].decode("utf-8", "replace")


async def fetch_https(base: str, channel: Channel, *,
                      transport: httpx.AsyncBaseTransport | None = None
                      ) -> tuple[bytes, str]:
    parts = urlsplit(base)
    if parts.scheme != "https" and parts.hostname not in LOOPBACK:
        raise ReleaseRejected("an https release feed must use https")
    out: list[bytes] = []
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, transport=transport) as client:
            for name, cap in ((RELEASE_NAME, MAX_RELEASE_BYTES),
                              (SIGNATURE_NAME, MAX_SIGNATURE_BYTES)):
                async with client.stream("GET", f"{base.rstrip('/')}/{channel}/{name}") as r:
                    if r.status_code != 200:
                        raise ReleaseUnavailable(f"the feed answered HTTP {r.status_code}")
                    out.append(await _read(r, cap, name))
    except httpx.HTTPError as e:
        raise ReleaseUnavailable(f"{type(e).__name__} talking to {parts.hostname}") from None
    return out[0], out[1].decode("utf-8", "replace")


async def fetch_dir(root: str, channel: Channel) -> tuple[bytes, str]:
    folder = Path(root) / channel
    try:
        raw = (folder / RELEASE_NAME).read_bytes()
        sig = (folder / SIGNATURE_NAME).read_bytes()
    except OSError:
        raise ReleaseUnavailable(f"no release published on {channel} in {root}") from None
    return raw, sig.decode("utf-8", "replace")


async def fetch(feed: str, channel: Channel, *,
                transport: httpx.AsyncBaseTransport | None = None) -> tuple[bytes, str]:
    if feed.startswith("oci://"):
        return await fetch_oci(feed.removeprefix("oci://"), channel, transport=transport)
    if feed.startswith("file://"):
        return await fetch_dir(feed.removeprefix("file://"), channel)
    if feed.startswith(("https://", "http://")):
        return await fetch_https(feed, channel, transport=transport)
    raise ReleaseRejected(f"unknown release feed {feed!r} (oci://, https:// or file://)")


async def resolve(feed: str, channel: Channel, key_text: str, *,
                  transport: httpx.AsyncBaseTransport | None = None,
                  now: datetime | None = None) -> ResolvedRelease:
    raw, sig = await fetch(feed, channel, transport=transport)
    rel = verify(raw, sig, key_text, channel=channel, now=now)
    return ResolvedRelease(feed=feed, channel=channel, raw=raw, signature=sig,
                           key_text=key_text, release=rel)


def shipped_key(bundle_dir: Path | None) -> str | None:
    """The release public key next to the deploy bundle (wheel or ``deploy/``)."""
    if bundle_dir is None:
        return None
    path = bundle_dir / KEY_REL
    return path.read_text("utf-8") if path.is_file() else None


def unreachable_text(feed: str, channel: Channel, why: str) -> str:
    return (f"this computer cannot read the SelfMCP release list ({feed}, channel "
            f"{channel}): {why}. Check the internet connection (an agent in a sandbox "
            "must approve the installer command with network access), then resume. "
            "Nothing was changed on the server")


def rejected_text(feed: str, why: str) -> str:
    return (f"the SelfMCP release list at {feed} was refused: {why}. Nothing was "
            "installed. Run the newest installer (uvx --refresh ...), and if this stays, "
            "report it to the project; do not install from a feed you do not trust")
