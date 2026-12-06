"""Advanced -> Usage statistics (ADR 0105): why sending is on or off, the last heartbeat
and daily report verbatim, on/off writes the setup choice, a new install id."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from selfmcp_core.contracts.stats import HeartbeatInputs, StatsInputs
from selfmcp_server.modules.telemetry import TelemetryAdmin, wizard_choice
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST
from selfmcp_server.modules.telemetry.reporter import (
    MemoryBeatStore,
    MemoryReportStore,
    Reporter,
)

from .conftest import flash_of

pytestmark = pytest.mark.panel


class Net:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes]] = []

    async def __call__(self, url: str, body: bytes) -> int:
        self.sent.append((url, body))
        return 204


def admin(tmp_path: Path, env_enabled: bool = True) -> tuple[TelemetryAdmin, Net]:
    async def collect() -> StatsInputs:
        return StatsInputs(version="0.1.0", platform="linux", ram_mb=4000, mode="cloud",
                           modules_on=["notes"])

    async def beat() -> HeartbeatInputs:
        return HeartbeatInputs(version="0.1.0", mode="cloud", active_clients=2,
                               families_used=["codex"], calls=5, connectors=1)

    net = Net()
    rep = Reporter(collect=collect, store=MemoryReportStore(), send=net,
                   choice=lambda: wizard_choice(tmp_path), env_enabled=env_enabled,
                   endpoint="https://collector.example.test", allow_list=ALLOW_LIST,
                   beat_collect=beat, beats=MemoryBeatStore())
    return TelemetryAdmin(rep, tmp_path), net


async def test_off_before_the_choice_then_on_and_verbatim(owner, tmp_path: Path) -> None:
    t, net = admin(tmp_path)
    owner.deps.telemetry = t
    page = (await owner.get("/panel/advanced/statistics")).text
    assert "has not been made yet" in page and "Nothing sent yet." in page
    assert "install_id (random, replaceable)" in page
    assert net.sent == []
    r = await owner.post("/panel/advanced/statistics/choice", {"statistics": "on"})
    assert flash_of(r) == "statistics_on"
    assert wizard_choice(tmp_path) is True
    assert await t.reporter.tick() == "sent"
    page = (await owner.get("/panel/advanced/statistics")).text
    assert "https://collector.example.test" in page and "collector answered 204" in page
    beat = json.loads(dict(net.sent)["https://collector.example.test/v1/heartbeat"])
    assert f"&#34;install_id&#34;: &#34;{beat['install_id']}&#34;" in page \
        or f'"install_id": "{beat["install_id"]}"' in page
    r = await owner.post("/panel/advanced/statistics/rotate")
    assert flash_of(r) == "statistics_rotated"
    assert await t.reporter.beats.install_id() != beat["install_id"]  # type: ignore[union-attr]
    r = await owner.post("/panel/advanced/statistics/choice", {"statistics": "off"})
    assert flash_of(r) == "statistics_off" and wizard_choice(tmp_path) is False
    assert await t.reporter.tick() == "off"


async def test_env_off_wins_and_is_explained(owner, tmp_path: Path) -> None:
    t, _ = admin(tmp_path, env_enabled=False)
    await t.set_choice(True)
    owner.deps.telemetry = t
    page = (await owner.get("/panel/advanced/statistics")).text
    assert "SELFMCP_TELEMETRY=0 is set" in page


async def test_screen_without_the_module_and_bad_input(owner) -> None:
    page = (await owner.get("/panel/advanced/statistics")).text
    assert "not running on this server" in page
    r = await owner.post("/panel/advanced/statistics/choice", {"statistics": "maybe"})
    assert flash_of(r) == "settings_bad"
    assert "Usage statistics" in (await owner.get("/panel/advanced")).text
