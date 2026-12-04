"""The relay accepts only the published payload, forwards only the body and
``content-type``, and never passes on who sent it (ARCH §12.2, S23; ADR 0075)."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from selfmcp_core.contracts.stats import RELAY_MAX_BYTES, RELAY_PATH, StatsInputs, build_payload
from selfmcp_core.testing.m6_fakes import FakeCollector
from selfmcp_telemetry_relay import create_app

pytestmark = pytest.mark.m6

DAILY = "0123456789abcdef" * 2
CLIENT_HEADERS = {"x-forwarded-for": "198.51.100.7", "x-real-ip": "198.51.100.7",
                  "user-agent": "owner-server/1.2", "cookie": "a=b", "forwarded": "for=x",
                  "content-type": "application/json"}


def _payload(**kw: Any) -> bytes:
    inp = StatsInputs(version="0.1.0", platform="linux", ram_mb=2000, mode="cloud",
                      clients_by_family={"claude-code": 2}, modules_on=["notes"],
                      catalog_ids_installed=["fetch"], **kw)
    return build_payload(inp, ["fetch"], DAILY).to_bytes()


@pytest.fixture
def collector() -> tuple[FakeCollector, list[httpx.Request], httpx.AsyncClient]:
    fake, raw = FakeCollector(), []

    def handle(req: httpx.Request) -> httpx.Response:
        raw.append(req)
        fake.accept(req.content, dict(req.headers))
        return httpx.Response(204)

    return fake, raw, httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def _post(app: Starlette, body: bytes, headers: dict[str, str] | None = None,
                ) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://relay.test") as c:
        return await c.post(RELAY_PATH, content=body, headers=headers or CLIENT_HEADERS)


async def test_forwards_the_exact_body_and_nothing_about_the_sender(collector: Any) -> None:
    fake, raw, client = collector
    app = create_app("http://collector.test/in", allow_list=["fetch"], client=client)
    body = _payload()
    r = await _post(app, body)
    assert r.status_code == 204
    assert len(raw) == 1 and raw[0].content == body
    sent = {k.lower(): v for k, v in raw[0].headers.items()}
    assert sent["content-type"] == "application/json"
    for k in ("x-forwarded-for", "x-real-ip", "cookie", "forwarded"):
        assert k not in sent
    assert "198.51.100.7" not in json.dumps(sent) and "owner-server" not in json.dumps(sent)
    assert fake.received[0][0].daily_id == DAILY


@pytest.mark.parametrize("body,status", [
    (b"not json", 400),
    (b"[]", 400),
    (json.dumps({"version": "0.1.0"}).encode(), 400),
    (b"x" * (RELAY_MAX_BYTES + 1), 413),
])
async def test_refuses_anything_else(collector: Any, body: bytes, status: int) -> None:
    _, raw, client = collector
    app = create_app("http://collector.test/in", client=client)
    assert (await _post(app, body)).status_code == status
    assert raw == []


async def test_refuses_extra_field_unknown_id_and_wrong_type(collector: Any) -> None:
    _, raw, client = collector
    app = create_app("http://collector.test/in", allow_list=["git"], client=client)
    d = json.loads(_payload())
    assert (await _post(app, json.dumps(d).encode())).status_code == 400  # fetch not allowed
    d["catalog_ids_allow_listed"] = []
    d["hostname"] = "my.server"
    assert (await _post(app, json.dumps(d).encode())).status_code == 400
    del d["hostname"]
    ok = json.dumps(d).encode()
    assert (await _post(app, ok, {"content-type": "text/plain"})).status_code == 415
    assert raw == []
    assert (await _post(app, ok)).status_code == 204


async def test_collector_down_is_502(collector: Any) -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    app = create_app("http://collector.test/in",
                     client=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    assert (await _post(app, _payload())).status_code == 502


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
async def live() -> AsyncIterator[tuple[str, list[tuple[bytes, dict[str, str]]]]]:
    """Relay and a stand-in collector as real HTTP servers on 127.0.0.1 (no hosting)."""
    got: list[tuple[bytes, dict[str, str]]] = []

    async def collect(request: Request) -> Response:
        got.append((await request.body(), dict(request.headers)))
        return Response(status_code=204)

    cport, rport = _free_port(), _free_port()
    servers = [
        uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/in", collect, methods=["POST"])]),
                                      host="127.0.0.1", port=cport, log_config=None,
                                      access_log=False)),
        uvicorn.Server(uvicorn.Config(create_app(f"http://127.0.0.1:{cport}/in"),
                                      host="127.0.0.1", port=rport, log_config=None,
                                      access_log=False, proxy_headers=False)),
    ]
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    for _ in range(200):
        if all(s.started for s in servers):
            break
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{rport}", got
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks)


async def test_runs_locally_end_to_end(live: Any) -> None:
    url, got = live
    body = _payload()
    async with httpx.AsyncClient() as c:
        r = await c.post(url + RELAY_PATH, content=body, headers=CLIENT_HEADERS)
        assert r.status_code == 204
        assert (await c.get(url + "/healthz")).text == "ok"
    assert got[0][0] == body
    assert "x-forwarded-for" not in got[0][1] and "cookie" not in got[0][1]
    assert "owner-server" not in json.dumps(got[0][1])


@pytest.mark.parametrize(("env", "ok"), [
    ({"SELFMCP_RELAY_COLLECTOR_URL": "https://collector.example/in",
      "SELFMCP_RELAY_ALLOW_LIST": "fetch, git"}, True),
    ({"SELFMCP_RELAY_COLLECTOR_URL": "http://127.0.0.1:9000/in",
      "SELFMCP_RELAY_ALLOW_LIST": "fetch"}, True),
    ({"SELFMCP_RELAY_COLLECTOR_URL": "https://collector.example/in"}, False),
    ({"SELFMCP_RELAY_COLLECTOR_URL": "https://collector.example/in",
      "SELFMCP_RELAY_ALLOW_LIST": " , "}, False),
    ({"SELFMCP_RELAY_COLLECTOR_URL": "http://collector.example/in",
      "SELFMCP_RELAY_ALLOW_LIST": "fetch"}, False),
    ({"SELFMCP_RELAY_ALLOW_LIST": "fetch"}, False)])
def test_process_needs_an_allow_list_and_https_collector(env: dict[str, str], ok: bool) -> None:
    from selfmcp_telemetry_relay import config_from_env

    if ok:
        cfg = config_from_env(env)
        assert cfg.allow_list and all(a == a.strip() for a in cfg.allow_list)
        assert cfg.host == "127.0.0.1"
    else:
        with pytest.raises(SystemExit):
            config_from_env(env)
