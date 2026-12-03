"""Embedder wire schema (ADR 0050). Pure; no model, no network."""

import pytest

from selfmcp_core.contracts.semantic import EMBED_MAX_BATCH, EmbedderStatus
from selfmcp_embedder import wire

pytestmark = pytest.mark.m4


def test_request_round_trip_and_limits():
    body = wire.embed_request(["a" * 5000, "b"], "query")
    texts, kind = wire.parse_embed_request(body)
    assert kind == "query" and len(texts[0]) == 2000 and texts[1] == "b"
    with pytest.raises(wire.WireError):
        wire.embed_request([], "query")
    with pytest.raises(wire.WireError):
        wire.parse_embed_request({"texts": ["x"] * (EMBED_MAX_BATCH + 1), "kind": "query"})
    with pytest.raises(wire.WireError):
        wire.parse_embed_request({"texts": ["x"], "kind": "document"})


def test_response_shape_is_checked():
    ok = {"model_id": "m", "dim": 2, "vectors": [[1, 0], [0.5, 0.5]]}
    assert wire.parse_embed_response(ok, n=2, dim=2) == [[1.0, 0.0], [0.5, 0.5]]
    for bad in ({**ok, "dim": 3}, {**ok, "vectors": [[1, 0]]}, {**ok, "vectors": [[1], [2]]}):
        with pytest.raises(wire.WireError):
            wire.parse_embed_response(bad, n=2, dim=2)


def test_status_round_trip():
    s = EmbedderStatus(False, "m", 384, "low_ram")
    assert wire.parse_status(wire.status_body(s)) == s
    with pytest.raises(wire.WireError):
        wire.parse_status({"reason": "because"})


def test_model_runtime_is_not_imported():
    import sys

    assert "onnxruntime" not in sys.modules
