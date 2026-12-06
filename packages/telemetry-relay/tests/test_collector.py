"""The collector (ADR 0105): published shapes only, once per id and hour/day, a limit per
address that never stores the address, the owner dashboard behind auth, retention."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from selfmcp_core.contracts.stats import (
    HEARTBEAT_PATH,
    RELAY_PATH,
    HeartbeatInputs,
    StatsInputs,
    build_heartbeat,
    build_payload,
)
from selfmcp_telemetry_relay.collector import (
    PROXY_HEADER,
    RateLimiter,
    config_from_env,
    create_collector_app,
)
from selfmcp_telemetry_relay.dashboard import CSP, CSS, STYLE_HASH
from selfmcp_telemetry_relay.store import CollectorStore

pytestmark = pytest.mark.m6

IP = "198.51.100.77"
PASSWORD = "correct-horse-battery-staple"
SECRET = "front-proxy-shared-secret-0105"
JSON = {"content-type": "application/json"}


class Now:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 6, 10, 15, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t


def beat(iid: str, **kw: Any) -> bytes:
    inp = HeartbeatInputs(**{"version": "0.1.0", "mode": "cloud", "active_clients": 1,
                             "families_used": ["claude-code"], "calls": 3,
                             "connectors": 2, **kw})
    return build_heartbeat(inp, iid).to_bytes()


def daily(did: str) -> bytes:
    inp = StatsInputs(version="0.1.0", platform="linux", ram_mb=4000, mode="local",
                      modules_on=["notes"], catalog_ids_installed=["fetch"])
    return build_payload(inp, ["fetch"], did).to_bytes()


def make(tmp_path: Path, **kw: Any) -> tuple[Any, CollectorStore, Now]:
    store, now = CollectorStore(tmp_path / "c" / "stats.sqlite3"), Now()
    opts: dict[str, Any] = {"allow_list": ["fetch"], "password": PASSWORD,
                            "proxy_secret": SECRET, "now": now, "trust_forwarded": True}
    opts.update(kw)
    return create_collector_app(store, **opts), store, now


async def post(app: Any, path: str, body: bytes, headers: dict[str, str] | None = None,
               ) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://collector.test") as c:
        return await c.post(path, content=body, headers={
            **JSON, "x-forwarded-for": IP, "user-agent": "selfmcp/0.1.0", **(headers or {})})


async def get(app: Any, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://collector.test") as c:
        return await c.get(path, headers=headers or {})


def basic(user: str, pw: str) -> dict[str, str]:
    return {"authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


async def test_heartbeats_dedup_per_hour_and_count(tmp_path: Path) -> None:
    app, store, now = make(tmp_path)
    a, b = "a" * 32, "b" * 32
    assert (await post(app, HEARTBEAT_PATH, beat(a))).status_code == 204
    assert (await post(app, HEARTBEAT_PATH, beat(a, calls=500))).status_code == 204
    assert store._one("SELECT count(*) FROM beat_hour")[0] == 1
    # the duplicate in the same hour changes nothing
    assert store._one("SELECT calls FROM install_day")[0] == "1-10"
    now.t += timedelta(hours=1)
    await post(app, HEARTBEAT_PATH, beat(a, families_used=["codex"], active_clients=4))
    await post(app, HEARTBEAT_PATH, beat(b, mode="cloud-tenant", version="0.2.0"))
    o = store.overview(now.t)
    assert (o.installs, o.online, o.dau, o.new_today) == (2, 2, 2, 2)
    row = store._one("SELECT active_clients, client_families FROM install_day "
                     "WHERE install_id = ?", (a,))
    assert row == ("4+", "claude-code,codex")  # highest bucket, union of families
    now.t += timedelta(minutes=71)
    assert store.overview(now.t).online == 0  # online = heartbeat in the last 70 min
    br = store.breakdown(now.t)
    assert br["mode"] == {"cloud": 1, "cloud-tenant": 1}
    assert br["version"] == {"0.1.0": 1, "0.2.0": 1}


async def test_daily_reports_once_per_id_and_day(tmp_path: Path) -> None:
    app, store, now = make(tmp_path)
    assert (await post(app, RELAY_PATH, daily("d" * 32))).status_code == 204
    assert (await post(app, RELAY_PATH, daily("d" * 32))).status_code == 204
    assert store._one("SELECT count(*) FROM daily_report")[0] == 1
    assert store.report_facets(now.t)["modules"] == {"notes": 1}


@pytest.mark.parametrize(("path", "body", "headers", "status"), [
    (HEARTBEAT_PATH, b"{}", None, 400),
    (HEARTBEAT_PATH, b"not json", None, 400),
    (HEARTBEAT_PATH, b"x" * 2000, None, 413),
    (HEARTBEAT_PATH, b"{}", {"content-type": "text/plain"}, 415),
    (RELAY_PATH, b"[]", None, 400),
])
async def test_refuses_anything_else(tmp_path: Path, path: str, body: bytes,
                                     headers: dict[str, str] | None, status: int) -> None:
    app, store, _ = make(tmp_path)
    assert (await post(app, path, body, headers)).status_code == status
    assert store.dump_text() == ""


async def test_extra_field_and_unlisted_catalog_id_refused(tmp_path: Path) -> None:
    app, store, _ = make(tmp_path)
    d = json.loads(beat("c" * 32)) | {"hostname": "box.example"}
    assert (await post(app, HEARTBEAT_PATH, json.dumps(d).encode())).status_code == 400
    p = json.loads(daily("e" * 32))
    p["catalog_ids_allow_listed"] = ["acme-private"]
    assert (await post(app, RELAY_PATH, json.dumps(p).encode())).status_code == 400
    assert store.dump_text() == ""


async def test_rate_limit_per_address_without_keeping_it(tmp_path: Path) -> None:
    app, _, _ = make(tmp_path, per_hour=3)
    codes = [(await post(app, HEARTBEAT_PATH, beat(f"{i:032x}"))).status_code
             for i in range(5)]
    assert codes == [204, 204, 204, 429, 429]
    other = await post(app, HEARTBEAT_PATH, beat("f" * 32), {"x-forwarded-for": "203.0.113.9"})
    assert other.status_code == 204


def test_limiter_keys_are_keyed_hashes_and_windows_reset() -> None:
    t = [0.0]
    lim = RateLimiter(1, clock=lambda: t[0])
    assert lim.allow(IP) and not lim.allow(IP)
    assert all(IP.encode() not in k for k in lim._seen)
    t[0] += 3600
    assert lim.allow(IP)


async def test_no_address_or_header_is_stored(tmp_path: Path) -> None:
    """Privacy: the file on disk holds only the closed-set values (ADR 0105)."""
    app, store, _ = make(tmp_path)
    await post(app, HEARTBEAT_PATH, beat("a" * 32))
    await post(app, RELAY_PATH, daily("d" * 32))
    text = store.dump_text()
    raw = b"".join(p.read_bytes() for p in (tmp_path / "c").iterdir())
    for leak in (IP, "selfmcp/0.1.0", "user-agent", "forwarded"):
        assert leak not in text
        assert leak.encode() not in raw
    stored = {k for (k,) in store._all("SELECT name FROM pragma_table_info('install_day')")}
    assert stored == {"install_id", "day", "version", "mode", "active_clients",
                      "client_families", "calls", "connectors"}


async def test_dashboard_needs_auth_and_renders_csp_safe(tmp_path: Path) -> None:
    app, _, _ = make(tmp_path)
    for i in range(3):
        await post(app, HEARTBEAT_PATH, beat(f"{i + 1:032x}"))
    await post(app, RELAY_PATH, daily("d" * 32))
    assert (await get(app, "/stats")).status_code == 401
    assert (await get(app, "/stats", basic("owner", "wrong-password"))).status_code == 401
    assert (await get(app, "/stats", basic("admin", PASSWORD))).status_code == 401
    assert (await get(app, "/stats", {PROXY_HEADER: "nope"})).status_code == 401
    r = await get(app, "/stats?span=7d", basic("owner", PASSWORD))
    assert r.status_code == 200
    assert r.headers["content-security-policy"] == CSP and "script" not in r.text.lower()
    assert ' style="' not in r.text and f"<style>{CSS}</style>" in r.text
    assert STYLE_HASH in CSP
    assert re.search(r"<b>3</b><span>online now", r.text)
    assert "<svg" in r.text and "<title>" in r.text
    r = await get(app, "/stats/?span=90d", {PROXY_HEADER: SECRET})
    assert r.status_code == 200 and 'href="?span=90d" aria-current=page' in r.text


async def test_dashboard_off_without_any_auth_configured(tmp_path: Path) -> None:
    app, _, _ = make(tmp_path, password=None, proxy_secret=None)
    assert (await get(app, "/stats", basic("owner", PASSWORD))).status_code == 404


def test_retention_folds_old_reports_and_drops_old_hours(tmp_path: Path) -> None:
    from selfmcp_core.contracts.stats import parse_heartbeat_body, parse_relay_body

    store = CollectorStore(tmp_path / "s.sqlite3")
    old = datetime(2026, 8, 1, 9, tzinfo=UTC)
    store.add_daily(parse_relay_body(daily("d" * 32)), old)
    store.add_heartbeat(parse_heartbeat_body(beat("a" * 32)), old)
    now = datetime(2026, 12, 6, 9, tzinfo=UTC)
    store.add_heartbeat(parse_heartbeat_body(beat("a" * 32)), now)
    store.prune(now)
    assert store._one("SELECT count(*) FROM daily_report")[0] == 0
    assert store._one("SELECT n FROM daily_agg WHERE field = 'modules' AND value = 'notes'"
                      )[0] == 1
    assert store._one("SELECT count(*) FROM beat_hour")[0] == 1
    assert store.retention(now, 30) == (1, 1)  # first seen in August, still reporting
    assert store.pruned_on() == "2026-12-06"


@pytest.mark.parametrize(("env", "ok"), [
    ({"SELFMCP_RELAY_ALLOW_LIST": "fetch"}, True),
    ({}, False),
    ({"SELFMCP_RELAY_ALLOW_LIST": "fetch", "SELFMCP_COLLECTOR_DASHBOARD_PASSWORD": "short"},
     False),
])
def test_process_config(env: dict[str, str], ok: bool) -> None:
    if ok:
        cfg = config_from_env(env)
        assert cfg.password is None and not cfg.trust_forwarded
    else:
        with pytest.raises(SystemExit):
            config_from_env(env)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
async def live(tmp_path: Path) -> AsyncIterator[tuple[str, CollectorStore]]:
    store = CollectorStore(tmp_path / "live.sqlite3")
    port = _free_port()
    app = create_collector_app(store, allow_list=["fetch"], password=PASSWORD)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None,
                                           access_log=False, proxy_headers=False))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}", store
    finally:
        server.should_exit = True
        await task


async def test_real_http_end_to_end(live: Any) -> None:
    url, store = live
    async with httpx.AsyncClient() as c:
        r = await c.post(url + HEARTBEAT_PATH, content=beat("a" * 32), headers=JSON)
        assert r.status_code == 204
        r = await c.post(url + RELAY_PATH, content=daily("d" * 32), headers=JSON)
        assert r.status_code == 204
        assert (await c.get(url + "/healthz")).text == "ok"
        page = await c.get(url + "/stats", auth=("owner", PASSWORD))
        assert page.status_code == 200 and "SelfMCP usage" in page.text
    assert store.overview(datetime.now(UTC)).online == 1
    assert "127.0.0.1" not in store.dump_text()
