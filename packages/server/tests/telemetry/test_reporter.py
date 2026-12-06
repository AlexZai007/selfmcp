"""Statistics sender: nothing before the wizard choice, once a day, same bytes on retry,
payload snapshot (ARCH §12.2, S23; ADR 0074 #6, ADR 0075)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.stats import STATS_FIELDS, StatsInputs, build_payload
from selfmcp_server.modules.telemetry import wizard_choice
from selfmcp_server.modules.telemetry.collect import ALLOW_LIST, modules_on
from selfmcp_server.modules.telemetry.reporter import MAX_ATTEMPTS, MemoryReportStore, Reporter

pytestmark = pytest.mark.m6

ROOT = Path(__file__).resolve().parents[4]
SNAPSHOT = Path(__file__).with_name("payload.snapshot.json")
INPUTS = StatsInputs(
    version="0.1.0", platform="linux", ram_mb=1980, mode="cloud",
    clients_by_family={"claude-code": 3, "claude-web": 1, "codex": 0, "mystery-app": 7},
    modules_on=["notes", "skills", "vault", "my-own-connector"],
    errors_by_kind={"error": 4, "timeout": 120, "secret-leak": 1},
    health={"hallucinated_calls": 2, "auto_fixes": 15},
    catalog_ids_installed=["fetch", "git", "acme-internal-crm"])
FIXED_ID = "5f0c" * 8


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


def _reporter(choice: bool | None = True, env: bool = True,
              endpoint: str | None = "http://127.0.0.1:9/", net: Net | None = None,
              ) -> tuple[Reporter, Net, list[int], Clock]:
    calls: list[int] = []

    async def collect() -> StatsInputs:
        calls.append(1)
        return INPUTS

    clock, n = Clock(), net or Net()
    return (Reporter(collect=collect, store=MemoryReportStore(), send=n,
                     choice=lambda: choice, env_enabled=env, endpoint=endpoint,
                     allow_list=ALLOW_LIST, clock=clock), n, calls, clock)


@pytest.mark.parametrize("choice,env,endpoint", [
    (None, True, "http://x/"),  # before the wizard choice
    (False, True, "http://x/"),  # owner said no
    (True, False, "http://x/"),  # SELFMCP_TELEMETRY=0
    (True, True, None),  # no endpoint configured (ADR 0002 Q4)
    (True, True, ""),
])
async def test_nothing_is_gathered_or_sent_unless_all_say_yes(
        choice: bool | None, env: bool, endpoint: str | None) -> None:
    rep, net, calls, _ = _reporter(choice, env, endpoint)
    assert await rep.tick() == "off"
    assert net.sent == [] and calls == []
    assert await rep.store.last() is None  # type: ignore[attr-defined]


async def test_once_a_day_and_a_fresh_id_each_day() -> None:
    rep, net, _, clock = _reporter()
    assert await rep.tick() == "sent"
    assert await rep.tick() == "already_sent"
    url, body = net.sent[0]
    assert url == "http://127.0.0.1:9/v1/stats"
    assert (await rep.store.last()).payload == body  # type: ignore[attr-defined, union-attr]
    clock.t += timedelta(days=1)
    assert await rep.tick() == "sent"
    ids = [json.loads(b)["daily_id"] for _, b in net.sent]
    assert len(net.sent) == 2 and ids[0] != ids[1]


async def test_retry_sends_the_same_bytes_then_gives_up() -> None:
    net = Net(status=503)
    rep, _, calls, clock = _reporter(net=net)
    for _ in range(MAX_ATTEMPTS):
        assert await rep.tick() == "failed"
    assert await rep.tick() == "gave_up"
    assert len({b for _, b in net.sent}) == 1 and len(calls) == 1
    net.status = 204
    clock.t += timedelta(days=1)
    assert await rep.tick() == "sent"


def test_payload_snapshot() -> None:
    """The bytes a server sends for fixed inputs. Any change to the payload changes this
    file and docs/TELEMETRY.md together (the wizard disclosure is pinned separately)."""
    body = build_payload(INPUTS, ALLOW_LIST, FIXED_ID).to_bytes()
    snap = json.loads(SNAPSHOT.read_text())
    assert json.loads(body) == snap
    assert body == json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()
    assert list(snap) == sorted(STATS_FIELDS)
    # what the owner's own names never reach
    for secret in ("mystery-app", "my-own-connector", "secret-leak", "acme-internal-crm"):
        assert secret not in body.decode()
    doc = (ROOT / "docs" / "TELEMETRY.md").read_text()
    blocks = [json.loads(m) for m in re.findall(r"```json\n(.*?)\n```", doc, re.S)]
    assert snap in blocks


def test_allow_list_is_the_curated_catalog_and_published() -> None:
    curated = sorted(p.name.removesuffix(".yaml") for p in (ROOT / "catalog" / "connectors")
                     .glob("*.yaml") if not p.name.endswith(".catalog.yaml"))
    assert sorted(ALLOW_LIST) == curated
    doc = (ROOT / "docs" / "TELEMETRY.md").read_text()
    for cid in ALLOW_LIST:
        assert f"`{cid}`" in doc


def test_wizard_choice_reads_the_setup_state(tmp_path: Path) -> None:
    assert wizard_choice(tmp_path) is None
    (tmp_path / "setup").mkdir()
    st = tmp_path / "setup" / "state.json"
    st.write_text(json.dumps({"statistics": None}))
    assert wizard_choice(tmp_path) is None
    st.write_text(json.dumps({"statistics": False}))
    assert wizard_choice(tmp_path) is False
    st.write_text(json.dumps({"statistics": True}))
    assert wizard_choice(tmp_path) is True
    st.write_text("{broken")
    assert wizard_choice(tmp_path) is None


def test_modules_on_counts_built_ins_only() -> None:
    reg: list[Any] = ["selfmcp_server.modules.notes", "selfmcp_server.modules.vault",
                      "selfmcp_server.calllog", "my_company.connector"]
    assert modules_on(reg) == ["notes", "vault"]


async def test_two_ticks_at_once_send_one_request() -> None:
    """``serve --workers N`` runs a loop per process: one holds the send, the other
    backs off (ADR 0080 #6)."""
    import asyncio

    class SlowNet(Net):
        async def __call__(self, url: str, body: bytes) -> int:
            await asyncio.sleep(0.05)
            return await super().__call__(url, body)

    net = SlowNet()
    rep, _, _, _ = _reporter(net=net)
    results = await asyncio.gather(rep.tick(), rep.tick())
    assert sorted(results) == ["busy", "sent"]
    assert len(net.sent) == 1
    assert await rep.tick() == "already_sent"


@pytest.mark.parametrize(("url", "env", "ok"), [
    (None, "prod", True), ("https://relay.example/", "prod", True),
    ("http://relay.example/", "prod", False), ("http://127.0.0.1:8090/", "dev", True),
    ("https://user:pw@relay.example/", "prod", False), ("https://relay.example/?k=v", "dev", False),
    ("ftp://relay.example/", "dev", False), ("https:///nohost", "prod", False)])
def test_endpoint_is_https_in_prod_and_plain(url: str | None, env: str, ok: bool) -> None:
    from selfmcp_server.modules.telemetry import check_endpoint

    if ok:
        assert check_endpoint(url, env) == url
    else:
        with pytest.raises(RuntimeError):
            check_endpoint(url, env)
