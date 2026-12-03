"""The embedder HTTP server (``selfmcp_embedder.wire``; ADR 0050 #6, ADR 0052).

Starlette on loopback or a Unix socket inside the compose network; no auth because only
the app reaches it (no published port). One request computes at a time (the model is
single-threaded by design, ARCH §22 D6); a second concurrent request gets 503 ``busy`` and
the caller falls back to lexical ranking. Texts are never logged.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from selfmcp_core.contracts.semantic import EMBED_DIM, EMBED_MODEL_DEFAULT, EmbedderStatus
from selfmcp_embedder import wire
from selfmcp_embedder.runtime import HashRuntime, ModelMissing, OnnxE5Runtime, Runtime, rss_mb

MAX_BODY = 256 * 1024


@dataclass(frozen=True)
class EmbedderConfig:
    """``SELFMCP_EMBEDDER_*``. ``enabled`` is the flag the app's ``semantic_enabled`` rule
    sets for this host; with it off the process answers ``/status`` and nothing else."""

    enabled: bool = False
    model_dir: Path | None = None
    model_id: str = EMBED_MODEL_DEFAULT
    fake: bool = False  # HashRuntime: tests / wiring checks only
    host: str = "127.0.0.1"
    port: int = 8090
    uds: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> EmbedderConfig:
        e = os.environ if env is None else env

        def flag(k: str) -> bool:
            return e.get(k, "").lower() in ("1", "true", "yes", "on")

        md = e.get("SELFMCP_EMBEDDER_MODEL_DIR")
        return cls(enabled=flag("SELFMCP_EMBEDDER_ENABLED"), model_dir=Path(md) if md else None,
                   model_id=e.get("SELFMCP_EMBEDDER_MODEL_ID", EMBED_MODEL_DEFAULT),
                   fake=flag("SELFMCP_EMBEDDER_FAKE"),
                   host=e.get("SELFMCP_EMBEDDER_HOST", "127.0.0.1"),
                   port=int(e.get("SELFMCP_EMBEDDER_PORT", "8090")),
                   uds=e.get("SELFMCP_EMBEDDER_UDS") or None)


def load_runtime(cfg: EmbedderConfig) -> tuple[Runtime | None, str | None]:
    """(runtime, off reason). Never raises: a missing model is a status, not a crash."""
    if not cfg.enabled:
        return None, "disabled"
    if cfg.fake:
        return HashRuntime(EMBED_DIM), None
    if cfg.model_dir is None:
        return None, "model_missing"
    try:
        return OnnxE5Runtime(cfg.model_dir, model_id=cfg.model_id), None
    except ModelMissing:
        return None, "model_missing"


async def read_capped(request: Request, limit: int) -> bytes | None:
    """The body, or None once it is (or says it is) larger than ``limit``: never buffers
    more than ``limit`` + one chunk, whatever the client sends."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                return None
        except ValueError:
            return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            return None
    return bytes(buf)


def build_app(runtime: Runtime | None, *, reason: str | None = None,
              model_id: str = EMBED_MODEL_DEFAULT) -> Starlette:
    lock = asyncio.Lock()

    def status() -> EmbedderStatus:
        if runtime is None:
            return EmbedderStatus(False, model_id, EMBED_DIM, reason or "unavailable",  # type: ignore[arg-type]
                                  rss_mb())
        return EmbedderStatus(True, runtime.model_id, runtime.dim, None, rss_mb())

    async def get_status(_: Request) -> JSONResponse:
        return JSONResponse(wire.status_body(status()))

    async def embed(request: Request) -> JSONResponse:
        if runtime is None:
            return JSONResponse({"error": "model_missing" if reason == "model_missing"
                                 else "unavailable"}, status_code=503)
        raw = await read_capped(request, MAX_BODY)
        if raw is None:
            return JSONResponse({"error": "bad_request"}, status_code=400)
        try:
            texts, kind = wire.parse_embed_request(json.loads(raw))
        except (ValueError, wire.WireError):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        if lock.locked():
            return JSONResponse({"error": "busy"}, status_code=503)
        async with lock:
            vectors = await asyncio.to_thread(runtime.embed, texts, kind)
        return JSONResponse({"model_id": runtime.model_id, "dim": runtime.dim,
                             "vectors": vectors})

    return Starlette(routes=[Route(wire.STATUS_PATH, get_status, methods=["GET"]),
                             Route(wire.EMBED_PATH, embed, methods=["POST"])])


def serve(cfg: EmbedderConfig | None = None) -> None:  # pragma: no cover - process entry
    import uvicorn

    cfg = cfg or EmbedderConfig.from_env()
    runtime, reason = load_runtime(cfg)
    app = build_app(runtime, reason=reason, model_id=cfg.model_id)
    if cfg.uds:
        uvicorn.run(app, uds=cfg.uds, log_level="warning", access_log=False)
    else:
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning", access_log=False)
