"""Semantic search seams: the embedder process and LLM tagging (PLAN M4; ARCH §3.8, §22 D6;
ADR 0050).

Both are owner-blocked for real runs: the embedder's RAM fit is measured on the B2 VPS and
tagging spends the owner's model key (B3). Everything here is built and tested against
``selfmcp_core.testing.m4_fakes`` (``FakeEmbedder``, ``FakeTagger``); no test may reach a
paid API.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from selfmcp_core.contracts.curated import TagError, validate_summary_words, validate_tags

# ------------------------------------------------------------------ embedder

EMBED_MODEL_DEFAULT = "intfloat/multilingual-e5-small"  # int8 ONNX, 384 dims (ARCH §3.8)
EMBED_DIM = 384  # == selfmcp_core.db.types.EMBEDDING_DIM
EMBED_BUDGET_MS = 150  # re-rank budget; skipped on timeout (U15)
EMBED_MAX_BATCH = 64
EMBED_MAX_CHARS = 2_000  # per text; longer input is cut by the caller
RERANK_LEXICAL_TOP = 50
RERANK_VECTOR_TOP = 10
SEMANTIC_MIN_HOST_MB = 3_072  # hosts >= 3 GB get it without a 2 GB measurement (§22 D6)

EmbedKind = Literal["query", "passage"]  # e5 prefixes "query: " / "passage: "
SemanticOffReason = Literal["disabled", "low_ram", "unavailable", "model_missing"]


class EmbedderUnavailable(RuntimeError):
    """Process down, model not loaded, or over budget: search falls back to lexical."""


@dataclass(frozen=True)
class EmbedderStatus:
    enabled: bool
    model_id: str
    dim: int
    reason: SemanticOffReason | None = None  # why off; ``status`` says it in plain words
    rss_mb: int | None = None


class Embedder(Protocol):
    """Client of the ``embedder`` process (``packages/embedder``). Vectors are L2-normalised,
    so cosine == dot product. Order of the output equals the input."""

    @property
    def model_id(self) -> str: ...
    @property
    def dim(self) -> int: ...

    async def embed(self, texts: Sequence[str], *, kind: EmbedKind) -> list[list[float]]: ...
    async def status(self) -> EmbedderStatus: ...


def semantic_enabled(*, host_ram_mb: int, fits_2gb: bool | None,
                     override: bool | None = None) -> tuple[bool, SemanticOffReason | None]:
    """ARCH §22 D6. ``fits_2gb`` is the WS-V #8 measurement (None until B2 runs it, read as
    "does not fit"). An owner override wins either way."""
    if override is not None:
        return (override, None if override else "disabled")
    if fits_2gb or host_ram_mb >= SEMANTIC_MIN_HOST_MB:
        return (True, None)
    return (False, "low_ram")


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        raise ValueError("vector sizes differ")
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return 0.0 if na == 0 or nb == 0 else dot / (na * nb)


@dataclass(frozen=True)
class SearchWeights:
    """ARCH §3.8 score; tuned by the eval harness, not by hand."""

    lexical: float = 0.45
    cosine: float = 0.35
    tag_match: float = 0.10
    usage: float = 0.10

    def score(self, *, lexical: float, cosine: float | None, tag_match: float,
              usage_30d: int) -> float:
        """``cosine=None`` (embedder off or timed out) redistributes its weight to lexical,
        so lexical-only ranking keeps the same scale."""
        lex_w = self.lexical + (self.cosine if cosine is None else 0.0)
        return (lex_w * lexical + self.cosine * (cosine or 0.0) + self.tag_match * tag_match
                + self.usage * math.log1p(max(usage_30d, 0)))


# ------------------------------------------------------------------ LLM tagging

TaggerProvider = Literal["anthropic", "openai"]
TAG_MAX_TOOLS_PER_REQUEST = 40
TAG_DESCRIPTION_CHARS = 600  # per tool, sent to the model; upstream text is untrusted


class TaggerUnavailable(RuntimeError):
    """No owner key, vault locked, provider error or budget spent: fall back to offline
    tags (ARCH §3.8 source 5)."""


class TaggerRejected(ValueError):
    """The model answered something that is not words-only tags: nothing is stored."""


@dataclass(frozen=True)
class TaggerConfig:
    provider: TaggerProvider
    model_id: str  # from config, never hard-coded in core
    key_ref: str  # vault ref of the owner's API key (``SecretResolver``)
    max_requests_per_day: int = 50


@dataclass(frozen=True)
class TagTool:
    name: str
    description: str  # cut to TAG_DESCRIPTION_CHARS by the caller
    params: tuple[str, ...] = ()  # parameter names + enum values (U6c)


@dataclass(frozen=True)
class TagRequest:
    upstream_id: str
    service_title: str
    tools: tuple[TagTool, ...]


@dataclass(frozen=True)
class ToolTags:
    name: str
    tags_en: tuple[str, ...]
    tags_ru: tuple[str, ...]


@dataclass(frozen=True)
class TagResult:
    summary_words: tuple[str, ...]
    tools: tuple[ToolTags, ...]
    model_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    dropped: tuple[str, ...] = field(default=())  # tools whose tags failed validation


class Tagger(Protocol):
    """Owner-key LLM tagging (ARCH §3.8 source 2). The answer is untrusted model output:
    ``check_tag_result`` decides what is stored, with source ``llm`` (unreviewed, half
    weight)."""

    async def tag(self, request: TagRequest) -> TagResult: ...


def check_tag_result(request: TagRequest, result: TagResult) -> TagResult:
    """Keep only tools that were asked for and whose tags pass the template; raise
    ``TaggerRejected`` when the summary is bad or nothing survives."""
    try:
        summary = validate_summary_words(result.summary_words)
    except TagError as e:
        raise TaggerRejected(f"summary: {e}") from None
    asked = {t.name for t in request.tools}
    kept: list[ToolTags] = []
    dropped: list[str] = []
    for t in result.tools:
        if t.name not in asked or any(k.name == t.name for k in kept):
            dropped.append(t.name)
            continue
        try:
            kept.append(ToolTags(t.name, validate_tags(t.tags_en, "en"),
                                 validate_tags(t.tags_ru, "ru")))
        except TagError:
            dropped.append(t.name)
    if not kept:
        raise TaggerRejected("no tool has valid tags")
    return TagResult(summary, tuple(kept), result.model_id, result.input_tokens,
                     result.output_tokens, tuple(dropped))
