"""App side of semantic search: the flag, the embedder client and the re-ranker (ARCH §3.8,
§22 D6; ADR 0050 #6, ADR 0052).

Behind a flag. ``semantic_state`` applies ``semantic_enabled``: an owner override
(``SELFMCP_SEMANTIC_ENABLED``) wins; otherwise hosts with >= 3 GB get it and 2 GB hosts only
once the WS-V #8 measurement (B2) says it fits (``SELFMCP_SEMANTIC_FITS_2GB``, unset = no).
``rerank`` re-orders the lexical top 50 by ``SearchWeights.score`` within a time budget;
any embedder problem keeps the lexical order (U15), so search never depends on it.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts import SearchHit
from selfmcp_core.contracts.semantic import (
    EMBED_BUDGET_MS,
    EMBED_DIM,
    EMBED_MAX_BATCH,
    EMBED_MODEL_DEFAULT,
    RERANK_LEXICAL_TOP,
    Embedder,
    EmbedderStatus,
    EmbedderUnavailable,
    EmbedKind,
    SearchWeights,
    SemanticOffReason,
    cosine,
    semantic_enabled,
)
from selfmcp_embedder import wire


class SemanticSettings(BaseSettings):
    """``SELFMCP_SEMANTIC_*``."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_SEMANTIC_", extra="ignore",
                                      frozen=True)

    enabled: bool | None = None  # owner override; None = decide by the host rule
    fits_2gb: bool | None = None  # WS-V #8 result (B2); None = not measured = no
    host_ram_mb: int | None = None  # None = read from the OS
    url: str = "http://embedder:8090"
    budget_ms: int = EMBED_BUDGET_MS


def host_ram_mb() -> int:
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024))
    except (ValueError, OSError, AttributeError):
        return 0


def semantic_state(settings: SemanticSettings | None = None
                   ) -> tuple[bool, SemanticOffReason | None]:
    s = settings or SemanticSettings()
    ram = s.host_ram_mb if s.host_ram_mb is not None else host_ram_mb()
    return semantic_enabled(host_ram_mb=ram, fits_2gb=s.fits_2gb, override=s.enabled)


class HttpEmbedder:
    """``contracts.semantic.Embedder`` over the embedder's HTTP wire."""

    def __init__(self, base_url: str, *, client: httpx.AsyncClient | None = None,
                 model_id: str = EMBED_MODEL_DEFAULT, dim: int = EMBED_DIM,
                 timeout_s: float = EMBED_BUDGET_MS / 1000) -> None:
        self.base = base_url.rstrip("/")
        self.client = client or httpx.AsyncClient()
        self._model_id = model_id
        self._dim = dim
        self.timeout_s = timeout_s

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, texts: Sequence[str], *, kind: EmbedKind) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), EMBED_MAX_BATCH):
            batch = list(texts[i:i + EMBED_MAX_BATCH])
            try:
                r = await self.client.post(self.base + wire.EMBED_PATH,
                                           json=wire.embed_request(batch, kind),
                                           timeout=self.timeout_s)
            except httpx.HTTPError as e:
                raise EmbedderUnavailable("embedder unreachable") from e
            if r.status_code != 200:
                raise EmbedderUnavailable(f"embedder answered {r.status_code}")
            try:
                body = r.json()
                if body.get("model_id") != self._model_id:
                    raise EmbedderUnavailable("embedder model changed")
                out += wire.parse_embed_response(body, n=len(batch), dim=self._dim)
            except (ValueError, wire.WireError) as e:
                raise EmbedderUnavailable("bad embedder answer") from e
        return out

    async def status(self) -> EmbedderStatus:
        try:
            r = await self.client.get(self.base + wire.STATUS_PATH, timeout=2.0)
            return wire.parse_status(r.json())
        except (httpx.HTTPError, ValueError, wire.WireError):
            return EmbedderStatus(False, self._model_id, self._dim, "unavailable")


def hit_text(hit: SearchHit) -> str:
    e = hit.entry
    return " ".join([e.name.replace("_", " "), e.purpose_line or e.description[:300],
                     *e.tags_en[:8], *e.tags_ru[:8]])


async def rerank(query: str, hits: Sequence[SearchHit], embedder: Embedder | None, *,
                 weights: SearchWeights | None = None, budget_ms: int = EMBED_BUDGET_MS,
                 usage: dict[str, float] | None = None) -> tuple[list[SearchHit], bool]:
    """(hits re-ordered, True if vectors were used). The lexical top ``RERANK_LEXICAL_TOP``
    is re-scored; the rest keeps its place after them. Scores are rescaled so lexical and
    cosine live on [0, 1] before ``SearchWeights.score``."""
    hits = list(hits)
    if embedder is None or len(hits) < 2 or not query.strip():
        return hits, False
    top, rest = hits[:RERANK_LEXICAL_TOP], hits[RERANK_LEXICAL_TOP:]
    w = weights or SearchWeights()
    try:
        vecs = await asyncio.wait_for(
            embedder.embed([query] + [hit_text(h) for h in top], kind="query"),
            timeout=budget_ms / 1000)
    except (TimeoutError, EmbedderUnavailable, ValueError):
        return hits, False
    qv, pv = vecs[0], vecs[1:]
    max_lex = max((h.score for h in top), default=0.0) or 1.0
    use = usage or {}
    scored: list[tuple[float, int, SearchHit]] = []
    for i, (h, v) in enumerate(zip(top, pv, strict=True)):
        cos = max(0.0, cosine(qv, v))
        tag = 1.0 if any(t in query.lower() for t in h.entry.tags_en + h.entry.tags_ru) else 0.0
        s = w.score(lexical=max(h.score, 0.0) / max_lex, cosine=cos, tag_match=tag,
                    usage_30d=int(use.get(h.entry.exposed_name, 0)))
        scored.append((s, -i, h))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [replace(h, score=s) for s, _, h in scored] + rest, True


def build_embedder(settings: SemanticSettings | None = None,
                   client: Any | None = None) -> HttpEmbedder | None:
    """The client when the flag says on, else None (search stays lexical)."""
    s = settings or SemanticSettings()
    on, _ = semantic_state(s)
    return HttpEmbedder(s.url, client=client, timeout_s=s.budget_ms / 1000) if on else None


__all__ = ["HttpEmbedder", "SemanticSettings", "build_embedder", "hit_text", "rerank",
           "semantic_state"]
