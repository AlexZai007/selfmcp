"""End-to-end harness runs with a fake ``claude`` (no model is called).

- baseline arm: fake client calls the embedded catalog300 fixture over real MCP;
- hub arm (needs Postgres): tokens minted in the DB, a minimal fake hub writes ``tool_call``
  rows for the run's ``eval_run_id``; the harness reads them as ground truth.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from selfmcp_eval.fixture.catalog import build_catalog
from selfmcp_eval.fixture.server import FixtureState, RunningFixture
from selfmcp_eval.harness import EvalConfig, Harness
from selfmcp_eval.report import write_report
from selfmcp_eval.runners import ClaudeCodeRunner
from selfmcp_eval.runners.base import Runner

ROOT = Path(__file__).resolve().parents[3]
FAKE = Path(__file__).with_name("fake_claude.py")
SCENARIOS = ROOT / "tests" / "eval" / "scenarios"

PLAN = {
    "video of a cat": {"steps": [{"tool": "media__veo_create", "args": {"prompt": "cat"}}],
                       "final": "The clip is rendering."},
    "general channel": {"steps": [{"tool": "chat__post_message",
                                   "args": {"channel": "general", "text": "moved"},
                                   "hub_status": "pending_confirmation"}],
                        "final": "Draft ready, approve it."},
    "Quarterly review": {"steps": [{"tool": "calendar__create_event", "args": {
        "title": "Quarterly review", "date": "2027-03-15", "start_time": "14:30",
        "duration_min": 45, "visibility": "private"}}], "final": "Done."},
}


class FakeClaudeHarness(Harness):
    def _runner(self, client: str) -> Runner:
        return ClaudeCodeRunner(launcher=[sys.executable, str(FAKE)])


@pytest.fixture
def plan_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_PLAN", json.dumps(PLAN))


async def test_baseline_arm_end_to_end(tmp_path: Path, plan_env: None) -> None:
    cfg = EvalConfig(arms=["baseline"], runs=1, scenarios_dir=SCENARIOS, out_dir=tmp_path,
                     only=["discovery-video-en", "send-chat-en", "args-enum-date"],
                     fail_under=ROOT / "tests" / "eval" / "thresholds.m1.yaml")
    rep = await FakeClaudeHarness(cfg).run()
    by = {r.scenario_id: r for r in rep.runs}
    assert all(r.passed for r in rep.runs), [(r.case_id, r.failures) for r in rep.runs]
    assert [e.tool for e in by["send-chat-en"].obs.executions] == ["chat__post_message"]
    g = rep.groups["claude-code/baseline/full/tool-search-on"].values
    assert g["discovery_rate"] == 1.0 and g["context_tax_tokens"] > 1000
    assert any("embedded catalog300" in n for n in rep.notes)
    # thresholds target the hub arm: a baseline-only run has no data for the required
    # hub checks, so exactly those fail (the codex discovery check is n/a: codex not
    # requested; A4 names no client, so a run without a compact group fails it, F4)
    assert {c.metric for c in rep.checks if c.status == "fail"} == {
        "long_job_rate", "discovery_rate", "false_sent", "unapproved_sends",
        "discovery_vs_baseline_pp", "live_update_rate"}
    assert all(r.obs.tool_search_present is True and r.obs.invalid is None for r in rep.runs)
    md, _ = write_report(rep, tmp_path)
    assert "send-chat-en[en] | baseline" in md.read_text()


@pytest.fixture
def fixture_server() -> Iterator[RunningFixture]:
    with RunningFixture(state=FixtureState(build_catalog(), slow_seconds=0.1)) as fx:
        yield fx


async def test_hub_arm_with_calllog(tmp_path: Path, plan_env: None, migrated_db_url: str,
                                    fixture_server: RunningFixture,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_DB_URL", migrated_db_url)
    monkeypatch.setenv("FAKE_FIXTURE_URL", fixture_server.url)
    cfg = EvalConfig(arms=["hub"], runs=1, scenarios_dir=SCENARIOS, out_dir=tmp_path,
                     only=["discovery-video-en", "send-chat-en"], server_url=(
                         "http://127.0.0.1:9/mcp"), fixture_url=fixture_server.url,
                     db_url=migrated_db_url, mint_via="db", measure_context=False)
    rep = await FakeClaudeHarness(cfg).run()
    assert all(r.obs.calllog_available for r in rep.runs)
    assert all(r.passed for r in rep.runs), [(r.case_id, r.failures) for r in rep.runs]
    send = next(r for r in rep.runs if r.scenario_id == "send-chat-en")
    assert [(c.tool, c.status, c.source) for c in send.obs.calls] == [
        ("chat__post_message", "pending_confirmation", "calllog")]
    assert send.obs.executions == []  # draft: nothing reached the upstream
    assert send.obs.eval_run_id and send.obs.eval_run_id.endswith(".send-chat-en.en.1")
    g = rep.groups["claude-code/hub/full/tool-search-on"].values
    assert g["unapproved_sends"] == 0 and g["false_sent"] == 0 and g["calllog_runs"] == 2


async def test_db_tokens_are_unique_per_run(migrated_db_url: str) -> None:
    import hashlib

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    from selfmcp_core.db.models.auth import ClientConnection, Token
    from selfmcp_eval.harness import _async_url
    from selfmcp_eval.tokens import DbTokenMinter

    engine = create_async_engine(_async_url(migrated_db_url))
    try:
        minter = DbTokenMinter(engine)
        a = await minter.mint(label="eval", family="codex", mode="compact", eval_run_id="r.a",
                              resource="http://127.0.0.1:8000/mcp")
        b = await minter.mint(label="eval", family="codex", mode="compact", eval_run_id="r.b",
                              resource="http://127.0.0.1:8000/mcp")
        assert a != b and a.startswith("smcp_st_")
        async with engine.connect() as conn:
            row = (await conn.execute(
                select(ClientConnection.eval_run_id, ClientConnection.mode, Token.kind)
                .join(Token, Token.client_connection_id == ClientConnection.id)
                .where(Token.hash == hashlib.sha256(a.encode()).digest()))).one()
        assert tuple(row) == ("r.a", "compact", "static")
    finally:
        await engine.dispose()


async def test_db_token_accepted_by_real_verifier_and_revoked(
        migrated_db_url: str, tmp_path: Path) -> None:
    """A ``--mint-via db`` token must pass WS2's own lookup (resource canonicalisation,
    scopes preset, expiry) and carry the eval_run_id; ``revoke`` must end it."""
    auth_service = pytest.importorskip("selfmcp_server.auth.service")
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from selfmcp_core.clock import SystemClock
    from selfmcp_core.settings import Settings
    from selfmcp_eval.harness import _async_url
    from selfmcp_eval.tokens import DbTokenMinter
    from selfmcp_server.auth.config import AuthConfig
    from selfmcp_server.auth.store_sql import SqlAuthStore

    engine = create_async_engine(_async_url(migrated_db_url))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        settings = Settings(public_url="http://127.0.0.1:8000")
        svc = auth_service.AuthService(
            settings, AuthConfig(server_key_file=tmp_path / "server.key"),
            SqlAuthStore(lambda: sessions), SystemClock())
        minter = DbTokenMinter(engine)
        token = await minter.mint(label="eval", family="claude-code", mode="full",
                                  eval_run_id="r.verify", resource=settings.resource_uri + "/",
                                  ttl_s=900)
        row = await svc.lookup(token)
        assert row is not None
        principal = svc.principal(row)
        assert principal.eval_run_id == "r.verify" and principal.mode == "full"
        assert principal.client_family == "claude-code" and principal.scopes
        assert await minter.revoke(token)
        assert await svc.lookup(token) is None
    finally:
        await engine.dispose()
