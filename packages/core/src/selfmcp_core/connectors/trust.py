"""Trust derivation (ARCH §4.4a, ADR 0020 #2).

Trust comes only from facts core observed about the source (``SourceOrigin``) and from the
release digest list of the running image. A manifest cannot raise it: trust keys are
rejected at parse, and nothing here reads the manifest.
"""

from __future__ import annotations

import hmac
import json
import posixpath
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_core.connectors import _text as T
from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_core.contracts.types import TRUST_ORDER, Trust

IMAGE_ROOT = "/app/connectors"
CATALOG_ROOT = "/app/catalog/connectors"  # the shipped catalog inside the app image
TRUSTED: frozenset[Trust] = frozenset({"first_party", "curated"})


@dataclass(frozen=True)
class ReleaseDigests:
    """Digests shipped with the running release (dev builds: the build's own list).

    ``connectors``: first-party id -> sha256 of the tarball of ``/app/connectors/<id>``.
    ``catalog``: curated catalog id -> artifact pin (lockfile hash / digest / commit).
    ``catalog_manifests``: curated catalog id -> ``manifest_hash`` of the shipped manifest.
    ``curated`` needs both: a copied manifest with the same pin but widened fields fails.
    """

    connectors: Mapping[str, str] = field(default_factory=dict)
    catalog: Mapping[str, str] = field(default_factory=dict)
    catalog_manifests: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ReleaseDigests:
        def table(key: str) -> dict[str, str]:
            raw = data.get(key, {})
            if not isinstance(raw, Mapping) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
                raise ValueError(f"release digests: {key} must map strings to strings")
            return dict(raw)
        return cls(connectors=table("connectors"), catalog=table("catalog"),
                   catalog_manifests=table("catalog_manifests"))

    @classmethod
    def load(cls, path: Path) -> ReleaseDigests:
        return cls.from_json(json.loads(path.read_text(encoding="utf-8")))


EMPTY_RELEASE = ReleaseDigests()


@dataclass(frozen=True)
class TrustDecision:
    trust: Trust
    reason: str  # shown on the review screen


def _same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a).lower(), str(b).lower())


def _image_id(path: str | None) -> str | None:
    """``/app/connectors/<id>`` exactly (normalised, no traversal) -> ``<id>``."""
    if not path or "\\" in path or "\x00" in path:
        return None
    norm = posixpath.normpath(path)
    if norm != path.rstrip("/") or posixpath.dirname(norm) != IMAGE_ROOT:
        return None
    cid = posixpath.basename(norm)
    return cid if T.CONNECTOR_ID.match(cid) else None


def _catalog_id(path: str | None) -> str | None:
    """``/app/catalog/connectors/<id>.yaml`` exactly (normalised) -> ``<id>``. A look-alike
    path elsewhere (e.g. inside an uploaded tarball under ``/data``) is not the catalog."""
    if not path or "\\" in path or "\x00" in path:
        return None
    norm = posixpath.normpath(path)
    if norm != path or ".." in norm.split("/"):
        return None
    head, name = posixpath.split(norm)
    if head != CATALOG_ROOT:
        return None
    if not name.endswith(".yaml"):
        return None
    cid = name.removesuffix(".yaml")
    return cid if T.CONNECTOR_ID.match(cid) else None


def explain_trust(origin: SourceOrigin, release: ReleaseDigests = EMPTY_RELEASE) -> TrustDecision:
    """Trust plus the reason, for the review screen."""
    k = origin.kind
    if k == "image":
        cid = _image_id(origin.path)
        if cid is None:
            return TrustDecision("user", "local code outside the app image connector folder")
        if not _same(origin.digest, release.connectors.get(cid)):
            return TrustDecision("user", f"{cid}: digest does not match this release")
        return TrustDecision("first_party", f"{cid}: shipped in this release, digest verified")
    if k == "catalog":
        cid = _catalog_id(origin.path)
        if cid is None:
            return TrustDecision("community", "not a file of the shipped curated catalog")
        if not _same(origin.digest, release.catalog.get(cid)):
            return TrustDecision("community", f"{cid}: artifact pin differs from the catalog")
        # ``SourceOrigin.manifest_hash`` is a pending contract field (shared change); until
        # core sets it, no catalog origin is curated: fail closed.
        seen = getattr(origin, "manifest_hash", None)
        if not _same(seen, release.catalog_manifests.get(cid)):
            return TrustDecision("community", f"{cid}: manifest differs from the shipped one")
        return TrustDecision("curated", f"{cid}: curated catalog entry, pin and manifest match")
    if k in ("registry", "paste", "git"):
        return TrustDecision("community", "third-party source, publisher not verified")
    if k == "upload":
        return TrustDecision("user", "uploaded by the owner")
    if k == "ai":
        return TrustDecision("ai", "written through connector scaffolding tools")
    raise ValueError(f"unknown origin kind {k!r}")


def derive_trust(origin: SourceOrigin, release: ReleaseDigests = EMPTY_RELEASE) -> Trust:
    """``first_party`` only for the image path + release digest; ``curated`` only for a
    shipped catalog file with a matching pin; everything else by origin kind."""
    return explain_trust(origin, release).trust


def at_least(trust: Trust, floor: Trust) -> bool:
    return TRUST_ORDER.index(trust) <= TRUST_ORDER.index(floor)


def is_trusted(trust: Trust) -> bool:
    """Pre-filled effects, honoured hints and a badge (ARCH §4.4a)."""
    return trust in TRUSTED
