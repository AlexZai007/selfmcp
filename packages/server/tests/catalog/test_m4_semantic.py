"""Semantic re-rank behind a flag, against the embedder app with a hash runtime and against
``FakeEmbedder`` (no model weights, no network; PLAN M4, ADR 0052)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from selfmcp_core.contracts import CatalogEntry, SearchHit
from selfmcp_core.contracts.semantic import EMBED_DIM, EmbedderUnavailable
from selfmcp_core.testing.m4_fakes import FakeEmbedder
from selfmcp_embedder.runtime import HashRuntime
from selfmcp_embedder.server import build_app
from selfmcp_server.catalog import semantic as S

pytestmark = [pytest.mark.m4, pytest.mark.semantic]


def _hit(name: str, desc: str, score: float, tags=()) -> SearchHit:
    e = CatalogEntry(id=hash(name) % 1000, upstream_id="u", namespace="ns", name=name,
                     exposed_name=f"ns__{name}", description=desc, purpose_line=desc,
                     input_schema={}, effect="read", tags_en=list(tags), tags_ru=[],
                     status="active", def_hash="h", pinned_manual=False, pinned_auto=False,
                     long_running=False, secret_slots=[])
    return SearchHit(e, score, None, False)


@pytest.mark.parametrize("override,fits,ram,expect", [
    (None, None, 2048, (False, "low_ram")),  # B2 not measured: a 2 GB host stays lexical
    (None, True, 2048, (True, None)),
    (None, None, 4096, (True, None)),
    (False, True, 8192, (False, "disabled")),
    (True, None, 1024, (True, None)),
])
def test_flag_follows_the_host_rule(override, fits, ram, expect):
    s = S.SemanticSettings(enabled=override, fits_2gb=fits, host_ram_mb=ram)
    assert S.semantic_state(s) == expect
    assert (S.build_embedder(s) is not None) == expect[0]


async def test_rerank_moves_the_semantic_match_up_and_keeps_the_rest():
    emb = FakeEmbedder(synonyms={"видео": "video", "ролик": "video"})
    # close lexical scores: the weights (0.45 lexical / 0.35 cosine) decide, not luck
    hits = [_hit("make_image", "Generate an image", 2.0),
            _hit("make_clip", "Generate a short video", 1.9),
            _hit("notes", "Write notes", 1.0)]
    out, used = await S.rerank("сделай видео", hits, emb)
    assert used and out[0].entry.name == "make_clip"
    assert {h.entry.name for h in out} == {"make_image", "make_clip", "notes"}


async def test_rerank_falls_back_to_lexical_order():
    hits = [_hit("a", "alpha", 2.0), _hit("b", "beta", 1.0)]
    assert await S.rerank("beta", hits, None) == (hits, False)
    assert await S.rerank("beta", hits, FakeEmbedder(down=True)) == (hits, False)

    class Slow(FakeEmbedder):
        async def embed(self, texts, *, kind):
            await asyncio.sleep(1)
            return await super().embed(texts, kind=kind)

    assert await S.rerank("beta", hits, Slow(), budget_ms=20) == (hits, False)


def _asgi_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e")


async def test_http_embedder_against_the_embedder_app():
    app = build_app(HashRuntime(EMBED_DIM, model_id="hash-test"))
    async with _asgi_client(app) as c:
        emb = S.HttpEmbedder("http://e", client=c, model_id="hash-test", timeout_s=5)
        vecs = await emb.embed(["video clip", "video", "notes"] * 30, kind="passage")
        assert len(vecs) == 90 and len(vecs[0]) == EMBED_DIM
        st = await emb.status()
        assert st.enabled and st.model_id == "hash-test"
        hits = [_hit("notes", "Write notes", 2.0), _hit("clip", "video clip", 1.5)]
        out, used = await S.rerank("video", hits, emb, budget_ms=5000)
        assert used and out[0].entry.name == "clip"
        wrong = S.HttpEmbedder("http://e", client=c, model_id="other", timeout_s=5)
        with pytest.raises(EmbedderUnavailable, match="model changed"):
            await wrong.embed(["x"], kind="query")


async def test_http_embedder_when_the_process_is_off():
    async with _asgi_client(build_app(None, reason="disabled")) as c:
        emb = S.HttpEmbedder("http://e", client=c, timeout_s=5)
        with pytest.raises(EmbedderUnavailable):
            await emb.embed(["x"], kind="query")
        st = await emb.status()
        assert not st.enabled and st.reason == "disabled"
    dead = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("down"))))
    emb = S.HttpEmbedder("http://e", client=dead)
    with pytest.raises(EmbedderUnavailable):
        await emb.embed(["x"], kind="query")
    assert (await emb.status()).reason == "unavailable"
