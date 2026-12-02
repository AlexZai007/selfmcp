"""PLAN WS2: p95 of /oauth/token under 200 ms (code exchange and refresh rotation)."""

from __future__ import annotations

import statistics
import time

import pytest

from .flows import FLOWS
from .test_oauth import exchange, setup_client

pytestmark = pytest.mark.perf


def test_token_endpoint_p95(make_harness):
    h = make_harness(token_per_ip_per_min=10_000)
    h.bootstrap_owner()
    flow = FLOWS[3]
    client_id, _ = setup_client(h, flow)
    timings: list[float] = []
    refresh = None
    for _ in range(10):
        code, verifier = h.authorize(client_id, flow.redirect_uri)
        t0 = time.perf_counter()
        r = exchange(h, client_id, code, verifier, flow.redirect_uri)
        timings.append(time.perf_counter() - t0)
        assert r.status_code == 200
        refresh = r.json()["refresh_token"]
    for _ in range(90):
        t0 = time.perf_counter()
        r = h.token(grant_type="refresh_token", client_id=client_id, refresh_token=refresh)
        timings.append(time.perf_counter() - t0)
        assert r.status_code == 200, r.text
        refresh = r.json()["refresh_token"]
    p95 = statistics.quantiles(timings, n=20)[-1]
    assert p95 < 0.200, f"p95 {p95 * 1000:.1f} ms"
