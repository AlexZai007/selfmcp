"""Embedder server and runtimes without model weights (ADR 0052)."""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

from selfmcp_core.contracts.semantic import EMBED_DIM, cosine
from selfmcp_embedder import wire
from selfmcp_embedder.runtime import HashRuntime, ModelMissing, OnnxE5Runtime
from selfmcp_embedder.server import MAX_BODY, EmbedderConfig, build_app, load_runtime

pytestmark = [pytest.mark.m4, pytest.mark.semantic]


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e")


def test_config_and_runtime_choice(tmp_path):
    assert load_runtime(EmbedderConfig()) == (None, "disabled")
    assert load_runtime(EmbedderConfig(enabled=True)) == (None, "model_missing")
    assert load_runtime(EmbedderConfig(enabled=True, model_dir=tmp_path)) == (None, "model_missing")
    rt, reason = load_runtime(EmbedderConfig(enabled=True, fake=True))
    assert isinstance(rt, HashRuntime) and reason is None
    cfg = EmbedderConfig.from_env({"SELFMCP_EMBEDDER_ENABLED": "1",
                                   "SELFMCP_EMBEDDER_MODEL_DIR": str(tmp_path),
                                   "SELFMCP_EMBEDDER_PORT": "9001"})
    assert cfg.enabled and cfg.model_dir == tmp_path and cfg.port == 9001 and not cfg.fake
    with pytest.raises(ModelMissing):
        OnnxE5Runtime(tmp_path)
    assert "onnxruntime" not in sys.modules  # never imported without weights


def test_hash_runtime_is_normalised_and_deterministic():
    rt = HashRuntime(EMBED_DIM)
    a, b, c = rt.embed(["video clip", "video clip", "tax report"], "passage")
    assert a == b and abs(cosine(a, a) - 1) < 1e-9 and cosine(a, c) < 0.5


async def test_embed_and_status_over_the_wire():
    async with _client(build_app(HashRuntime(EMBED_DIM))) as c:
        r = await c.post(wire.EMBED_PATH, json=wire.embed_request(["a", "b"], "query"))
        assert r.status_code == 200
        assert len(wire.parse_embed_response(r.json(), n=2, dim=EMBED_DIM)) == 2
        assert (await c.post(wire.EMBED_PATH, json={"texts": [], "kind": "query"})).json() == \
            {"error": "bad_request"}
        r = await c.post(wire.EMBED_PATH, content=b"x" * 300_000)
        assert r.status_code == 400
        st = wire.parse_status((await c.get(wire.STATUS_PATH)).json())
        assert st.enabled and st.dim == EMBED_DIM


async def test_oversized_body_is_refused_without_buffering_it():
    sent = 0

    async def endless():  # no Content-Length: chunked, never ends on its own
        nonlocal sent
        while True:
            sent += 64 * 1024
            yield b"x" * (64 * 1024)

    async with _client(build_app(HashRuntime(EMBED_DIM))) as c:
        r = await c.post(wire.EMBED_PATH, content=endless())
        assert r.status_code == 400 and sent <= MAX_BODY + 2 * 64 * 1024
        r = await c.post(wire.EMBED_PATH, content=b"{}",
                         headers={"content-length": str(MAX_BODY + 1)})
        assert r.status_code == 400


async def test_off_process_answers_status_only():
    async with _client(build_app(None, reason="model_missing")) as c:
        r = await c.post(wire.EMBED_PATH, json=wire.embed_request(["a"], "query"))
        assert r.status_code == 503 and r.json() == {"error": "model_missing"}
        st = wire.parse_status((await c.get(wire.STATUS_PATH)).json())
        assert not st.enabled and st.reason == "model_missing"


async def test_second_concurrent_request_is_busy_not_queued():
    gate = asyncio.Event()

    class Slow(HashRuntime):
        def embed(self, texts, kind):
            import time
            while not gate.is_set():
                time.sleep(0.01)
            return super().embed(texts, kind)

    async with _client(build_app(Slow(EMBED_DIM))) as c:
        body = wire.embed_request(["a"], "query")
        first = asyncio.create_task(c.post(wire.EMBED_PATH, json=body))
        await asyncio.sleep(0.1)
        second = await c.post(wire.EMBED_PATH, json=body)
        gate.set()
        assert second.status_code == 503 and second.json() == {"error": "busy"}
        assert (await first).status_code == 200


def test_model_files_are_not_in_the_package():
    pkg = Path(__file__).resolve().parents[1] / "src"
    assert not list(pkg.rglob("*.onnx"))
