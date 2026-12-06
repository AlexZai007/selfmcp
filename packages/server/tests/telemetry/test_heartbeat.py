"""Hourly heartbeat: the same send rule, at most one per hour, a random rotatable install
id, closed values only, snapshot = docs/TELEMETRY.md (ADR 0105)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from selfmcp_core.contracts.stats import (
    DEFAULT_ENDPOINT,
    HEARTBEAT_FIELDS,
    HeartbeatInputs,
    PayloadError,
    StatsInputs,
    build_heartbeat,
    parse_heartbeat_body,
)
from selfmcp_server.modules.telemetry import TelemetrySettings
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST
from selfmcp_server.modules.telemetry.reporter import (
    MemoryBeatStore,
    MemoryReportStore,
    Reporter,
)

INPUTS = StatsInputs(version="0.1.0", platform="linux", ram_mb=1980, mode="cloud")


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.t


class Net:
    def __init__(self, status: int = 204) -> None:
        self.status, self.sent = status, []  # type: ignore[var-annotated]

    async def __call__(self, url: str, body: bytes) -> int:
        self.sent.append((url, body))
        return self.status

pytestmark = pytest.mark.m6

ROOT = Path(__file__).resolve().parents[4]
SNAPSHOT = Path(__file__).with_name("heartbeat.snapshot.json")
BEAT = HeartbeatInputs(version="0.1.0", mode="cloud", active_clients=3,
                       families_used=["claude-code", "my-secret-agent"], calls=42,
                       connectors=4)
FIXED_ID = "5f0c" * 8


def _reporter(choice: bool | None = True, env: bool = True,
              endpoint: str | None = "http://127.0.0.1:9/",
              ) -> tuple[Reporter, Net, Clock, MemoryBeatStore]:
    async def collect() -> StatsInputs:
        return INPUTS

    async def beat() -> HeartbeatInputs:
        return BEAT

    clock, net, beats = Clock(), Net(), MemoryBeatStore()
    rep = Reporter(collect=collect, store=MemoryReportStore(), send=net,
                   choice=lambda: choice, env_enabled=env, endpoint=endpoint,
                   allow_list=ALLOW_LIST, clock=clock, beat_collect=beat, beats=beats)
    return rep, net, clock, beats


def _beats(net: Net) -> list[dict[str, object]]:
    return [json.loads(b) for u, b in net.sent if u.endswith("/v1/heartbeat")]


@pytest.mark.parametrize("choice,env,endpoint", [
    (None, True, "http://x/"), (False, True, "http://x/"), (True, False, "http://x/"),
    (True, True, None), (True, True, "")])
async def test_no_heartbeat_unless_all_say_yes(choice: bool | None, env: bool,
                                               endpoint: str | None) -> None:
    rep, net, _, beats = _reporter(choice, env, endpoint)
    assert await rep.tick() == "off"
    assert await rep.beat() == "off"
    assert net.sent == [] and beats.id is None and beats.beat is None


async def test_one_heartbeat_an_hour_with_a_stable_id() -> None:
    rep, net, clock, beats = _reporter()
    assert await rep.tick() == "sent"  # daily report + first heartbeat
    assert await rep.beat() == "not_due"
    clock.t += timedelta(minutes=30)
    assert await rep.tick() == "already_sent"
    assert len(_beats(net)) == 1
    clock.t += timedelta(minutes=31)
    await rep.tick()
    sent = _beats(net)
    assert len(sent) == 2 and sent[0]["install_id"] == sent[1]["install_id"]
    assert beats.beat is not None and json.loads(beats.beat.body) == sent[1]
    assert beats.beat.status == 204
    assert [u for u, _ in net.sent].count("http://127.0.0.1:9/v1/heartbeat") == 2


async def test_rotate_gives_a_new_unlinked_id() -> None:
    rep, net, clock, beats = _reporter()
    await rep.beat()
    old = await beats.install_id()
    await beats.rotate()
    clock.t += timedelta(hours=1)
    await rep.beat()
    ids = [b["install_id"] for b in _beats(net)]
    assert ids[0] == old and ids[1] != old and re.fullmatch(r"[0-9a-f]{32}", str(ids[1]))


async def test_failed_heartbeat_is_recorded_and_waits_an_hour() -> None:
    rep, net, clock, beats = _reporter()
    net.status = 503
    assert await rep.beat() == "failed"
    assert beats.beat is not None and beats.beat.status == 503
    assert await rep.beat() == "not_due"
    net.status = 204
    clock.t += timedelta(minutes=55)
    assert await rep.beat() == "sent"


def test_heartbeat_snapshot_and_docs() -> None:
    body = build_heartbeat(BEAT, FIXED_ID).to_bytes()
    snap = json.loads(SNAPSHOT.read_text())
    assert json.loads(body) == snap
    assert body == json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()
    assert list(snap) == sorted(HEARTBEAT_FIELDS)
    assert "my-secret-agent" not in body.decode()
    doc = (ROOT / "docs" / "TELEMETRY.md").read_text()
    blocks = [json.loads(m) for m in re.findall(r"```json\n(.*?)\n```", doc, re.S)]
    assert snap in blocks


@pytest.mark.parametrize("bad", [
    {"extra": 1}, {"install_id": "host-01.example"}, {"mode": "saas"},
    {"active_clients": "5"}, {"client_families": ["cursor"]}, {"calls": "37"},
    {"connectors": "12"}, {"version": "latest"}])
def test_heartbeat_outside_the_closed_set_is_refused(bad: dict[str, object]) -> None:
    d = build_heartbeat(BEAT, FIXED_ID).to_json() | bad
    with pytest.raises(PayloadError):
        parse_heartbeat_body(json.dumps(d).encode())


def test_default_endpoint_and_empty_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_server.modules.telemetry import check_endpoint

    monkeypatch.delenv("SELFMCP_TELEMETRY_ENDPOINT", raising=False)
    assert TelemetrySettings().endpoint == DEFAULT_ENDPOINT == "https://selfmcp.dev"
    assert check_endpoint(TelemetrySettings().endpoint, "prod") == DEFAULT_ENDPOINT
    monkeypatch.setenv("SELFMCP_TELEMETRY_ENDPOINT", "")
    assert check_endpoint(TelemetrySettings().endpoint, "prod") is None
