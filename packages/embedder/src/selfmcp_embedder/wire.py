"""HTTP wire schema between the app and the embedder process (ADR 0050). Pure data, shared
by both sides so they cannot drift.

``POST /embed``  ``{"texts": [...], "kind": "query"|"passage"}``
               -> ``{"model_id": str, "dim": int, "vectors": [[float, ...], ...]}``
``GET /status``  -> ``{"enabled": bool, "model_id": str, "dim": int, "reason": str|null,
                       "rss_mb": int|null}``
Errors: HTTP 503 ``{"error": "unavailable"|"model_missing"|"busy"}``, 400 ``{"error":
"bad_request"}``. Texts are never logged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from selfmcp_core.contracts.semantic import (
    EMBED_MAX_BATCH,
    EMBED_MAX_CHARS,
    EmbedderStatus,
    EmbedKind,
)

EMBED_PATH = "/embed"
STATUS_PATH = "/status"
ERRORS = ("unavailable", "model_missing", "busy", "bad_request")
KINDS: tuple[EmbedKind, ...] = ("query", "passage")


class WireError(ValueError):
    pass


def embed_request(texts: Sequence[str], kind: EmbedKind) -> dict[str, Any]:
    if kind not in KINDS:
        raise WireError("kind")
    if not 1 <= len(texts) <= EMBED_MAX_BATCH:
        raise WireError("batch size")
    return {"texts": [t[:EMBED_MAX_CHARS] for t in texts], "kind": kind}


def parse_embed_request(body: Mapping[str, Any]) -> tuple[list[str], EmbedKind]:
    texts, kind = body.get("texts"), body.get("kind")
    if (not isinstance(texts, list) or not all(isinstance(t, str) for t in texts)
            or not 1 <= len(texts) <= EMBED_MAX_BATCH or kind not in KINDS):
        raise WireError("bad_request")
    return [t[:EMBED_MAX_CHARS] for t in texts], kind  # type: ignore[return-value]


def parse_embed_response(body: Mapping[str, Any], *, n: int, dim: int) -> list[list[float]]:
    vectors = body.get("vectors")
    if body.get("dim") != dim or not isinstance(vectors, list) or len(vectors) != n:
        raise WireError("shape")
    out: list[list[float]] = []
    for v in vectors:
        if not isinstance(v, list) or len(v) != dim:
            raise WireError("shape")
        out.append([float(x) for x in v])
    return out


def status_body(s: EmbedderStatus) -> dict[str, Any]:
    return {"enabled": s.enabled, "model_id": s.model_id, "dim": s.dim, "reason": s.reason,
            "rss_mb": s.rss_mb}


def parse_status(body: Mapping[str, Any]) -> EmbedderStatus:
    reason = body.get("reason")
    if reason not in (None, "disabled", "low_ram", "unavailable", "model_missing"):
        raise WireError("reason")
    return EmbedderStatus(bool(body.get("enabled")), str(body.get("model_id", "")),
                          int(body.get("dim", 0)), reason, body.get("rss_mb"))
