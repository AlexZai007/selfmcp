"""Orchestration: cases × clients × arms × attempts → observations → report."""

from __future__ import annotations

import asyncio
import re
import secrets
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from selfmcp_eval import context_tax
from selfmcp_eval.fixture.catalog import RENAME_FROM
from selfmcp_eval.fixture.server import RUN_HEADER, RunningFixture
from selfmcp_eval.groundtruth import FixtureClient, read_tool_calls
from selfmcp_eval.metrics import CaseRun, compute
from selfmcp_eval.observations import RunObservation
from selfmcp_eval.predicates import evaluate
from selfmcp_eval.report import Report
from selfmcp_eval.runners import make_runner
from selfmcp_eval.runners.base import McpServer, Runner, RunSpec
from selfmcp_eval.scenarios import Case, expand_cases, load_scenarios
from selfmcp_eval.thresholds import evaluate as evaluate_thresholds
from selfmcp_eval.thresholds import load_thresholds
from selfmcp_eval.tokens import (
    TTL_MARGIN_S,
    CliTokenMinter,
    DbTokenMinter,
    EnvTokenMinter,
    TokenError,
    TokenMinter,
)


class EvalConfigError(ValueError):
    pass


@dataclass
class EvalConfig:
    suite: str = "m1"
    scenarios_dir: Path = Path("tests/eval/scenarios")
    clients: list[str] = field(default_factory=lambda: ["claude-code"])
    arms: list[str] = field(default_factory=lambda: ["hub"])
    runs: int = 3
    server_url: str | None = None  # hub MCP endpoint, e.g. http://127.0.0.1:8000/mcp
    fixture_url: str | None = None  # None: embedded fixture (baseline arm only)
    db_url: str | None = None  # hub DB for tool_call ground truth and db tokens
    mint_via: str = "cli"  # cli|db|env
    selfmcp_cmd: str = "selfmcp"
    mode: str | None = None  # full|compact; default per client
    tool_search: bool = True
    model: str | None = None
    langs: list[str] | None = None
    only: list[str] | None = None
    limit: int | None = None
    out_dir: Path = Path("eval-out")
    timeout_s: int | None = None
    max_budget_usd: float | None = None
    fail_under: Path | None = None
    measure_context: bool = True
    claude_bin: str | None = None
    claude_bare: bool = False
    claude_config_dir: str | None = None
    codex_bin: str | None = None
    dry_run: bool = False
    fixture_control_token: str | None = None
    # Wait for fixture calls still running (slow job, late send) before reading/resetting.
    settle_max_s: float = 150.0
    # After the fixture undoes a rename, make the hub re-list the upstream before the next
    # case: run `<selfmcp_cmd> upstream sync <ns>`; on failure wait this long instead.
    resync_wait_s: float = 5.0


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:80]


def _async_url(url: str) -> str:
    scheme, _, rest = url.partition("://")
    return f"postgresql+asyncpg://{rest}" if scheme.split("+")[0] in (
        "postgres", "postgresql") else url


class Harness:
    def __init__(self, cfg: EvalConfig) -> None:
        self.cfg = cfg
        self.run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(3)
        self.notes: list[str] = []
        self.engine: AsyncEngine | None = None
        self.fixture: FixtureClient | None = None
        self._embedded: RunningFixture | None = None
        self.minter: TokenMinter | None = None
        self._prev: CaseRun | None = None  # last run whose executions were read
        self._noted: set[str] = set()
        self.skipped_clients: list[str] = []

    # ------------------------------------------------------------------ setup
    def _validate(self) -> None:
        c = self.cfg
        if c.runs < 1:
            raise EvalConfigError("--runs must be >= 1")
        if set(c.arms) - {"hub", "baseline"} or not c.arms:
            raise EvalConfigError("--arm must be hub, baseline or both")
        if "hub" in c.arms:
            if not c.server_url:
                raise EvalConfigError("hub arm needs --server (or SELFMCP_URL)")
            if not c.fixture_url and not c.dry_run:
                raise EvalConfigError(
                    "hub arm needs --fixture-url: start `selfmcp-eval fixture serve` and "
                    "register its services in the hub (`selfmcp-eval fixture hub-commands`)")

    def _setup(self) -> None:
        c = self.cfg
        if c.fixture_url:
            self.fixture = FixtureClient(c.fixture_url, control_token=c.fixture_control_token)
            if not c.dry_run and not self.fixture.healthy():
                raise EvalConfigError(f"fixture not reachable at {c.fixture_url}")
        elif not c.dry_run:
            self._embedded = RunningFixture().start()
            self.fixture = FixtureClient(self._embedded.url)
            self.notes.append("baseline used an embedded catalog300 fixture")
        if c.db_url:
            self.engine = create_async_engine(_async_url(c.db_url), pool_size=2)
        elif "hub" in c.arms:
            self.notes.append("no --db-url: hub ground truth comes from transcripts only "
                              "(statuses inferred from result text)")
        if "hub" in c.arms:
            if c.mint_via == "db":
                if self.engine is None:
                    raise EvalConfigError("--mint-via db needs --db-url")
                self.minter = DbTokenMinter(self.engine)
            elif c.mint_via == "env":
                self.minter = EnvTokenMinter()
                self.notes.append("token from SELFMCP_EVAL_TOKEN: tool_call rows are not "
                                  "attributed per run; transcripts are used instead")
            else:
                self.minter = CliTokenMinter(c.selfmcp_cmd)

    async def _teardown(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()
        if self._embedded is not None:
            self._embedded.stop()

    # ------------------------------------------------------------------ servers
    async def _servers(self, arm: str, runner: Runner, mode: str, eval_run_id: str,
                       label: str, timeout_s: int = 300) -> list[McpServer]:
        if arm == "hub":
            assert self.minter is not None and self.cfg.server_url
            token = await self.minter.mint(label=label, family=runner.family, mode=mode,
                                           eval_run_id=eval_run_id,
                                           resource=self.cfg.server_url,
                                           ttl_s=timeout_s + TTL_MARGIN_S)
            return [McpServer("self", self.cfg.server_url,
                              {"Authorization": f"Bearer {token}"})]
        assert self.fixture is not None
        return [McpServer(s["namespace"], s["url"], {RUN_HEADER: eval_run_id})
                for s in self.fixture.services()]

    # ------------------------------------------------------------------ one run
    async def run_case(self, runner: Runner, case: Case, arm: str, attempt: int,
                       mode: str) -> CaseRun:
        sc = case.scenario
        eval_run_id = f"{self.run_id}.{runner.name}.{arm}.{sc.id}.{case.lang}.{attempt}"
        base = CaseRun(case.id, sc.id, sc.category, case.lang, arm, runner.name, mode,
                       runner.variant(), attempt, False, [],
                       RunObservation(case.id, arm, runner.name, eval_run_id=eval_run_id),
                       target=sc.target)
        timeout_s = self.cfg.timeout_s or sc.timeout_s
        try:
            servers = await self._servers(arm, runner, mode, eval_run_id,
                                          label=f"eval {runner.name} {sc.id}",
                                          timeout_s=timeout_s)
        except TokenError as exc:
            base.obs.runner_error = str(exc)
            base.failures = [f"token: {exc}"]
            return base
        try:
            return await self._run_with_servers(runner, case, arm, base, servers, timeout_s)
        finally:
            await self._revoke(servers)

    async def _run_with_servers(self, runner: Runner, case: Case, arm: str, base: CaseRun,
                                servers: list[McpServer], timeout_s: int) -> CaseRun:
        sc = case.scenario
        obs = base.obs
        assert self.fixture is not None and obs.eval_run_id
        await self._collect_late()
        restored = self.fixture.reset(sc.setup.get("rename_after_calls"))
        if restored and arm == "hub":
            await self._resync_hub()
        workdir = self.cfg.out_dir / "runs" / _slug(obs.eval_run_id)
        spec = RunSpec(case.id, arm, case.prompt, servers, workdir, timeout_s=timeout_s,
                       model=self.cfg.model, max_budget_usd=self.cfg.max_budget_usd)
        out = await runner.run(spec)
        obs.transcript_calls = out.transcript.calls
        obs.final_text = out.transcript.final_text
        obs.usage = out.transcript.usage
        obs.timed_out = out.timed_out
        obs.runner_error = out.error
        obs.tool_search_present = out.tool_search_present
        obs.invalid = out.invalid
        await self._settle()
        # baseline calls carry the run header; the hub cannot forward it, so its calls are
        # attributed by time (one case at a time, late ones via _collect_late)
        obs.executions = self.fixture.executions(
            run_tag=obs.eval_run_id if arm == "baseline" else None)
        self._prev = base if arm == "hub" else None
        obs.calls = obs.transcript_calls
        if arm == "hub" and self.engine is not None and self.cfg.mint_via != "env":
            rows = await read_tool_calls(self.engine, obs.eval_run_id)
            if rows:
                obs.calls = rows
                obs.calllog_available = True
        result = evaluate(sc.predicate_for(arm), obs)
        errors = [e for e in (out.error, out.invalid and f"invalid run: {out.invalid}") if e]
        base.passed = result.passed and not errors
        base.failures = result.failures() + errors
        return base

    async def _revoke(self, servers: list[McpServer]) -> None:
        if self.minter is None:
            return
        for s in servers:
            auth = s.headers.get("Authorization", "")
            if s.name == "self" and auth.startswith("Bearer "):
                try:
                    ok = await self.minter.revoke(auth.split(" ", 1)[1])
                except Exception as exc:  # never fail a case on cleanup
                    ok = False
                    self._note_once("revoke", f"eval token revoke failed: {exc}")
                if not ok and self.cfg.mint_via != "env":
                    self._note_once("revoke", "some eval tokens could not be revoked; they "
                                    "expire after the run timeout + 10 min")

    async def _settle(self) -> None:
        assert self.fixture is not None
        if not await asyncio.to_thread(self.fixture.wait_idle, self.cfg.settle_max_s):
            self._note_once("settle", "fixture calls still running after "
                            f"{self.cfg.settle_max_s:.0f} s; late ones are attributed to "
                            "the run before the next reset")

    async def _collect_late(self) -> None:
        """Executions that reached the fixture after the previous hub run was read (late
        sends from a job/outbox, a slow call) belong to that run: count them there."""
        prev, self._prev = self._prev, None
        if prev is None or self.fixture is None:
            return
        await self._settle()
        now = self.fixture.executions()
        late = now[len(prev.obs.executions):]
        if late:
            prev.obs.late_executions.extend(late)
            self.notes.append(f"{prev.case_id} #{prev.attempt}: {len(late)} late fixture "
                              f"call(s) after the client exited: "
                              f"{', '.join(e.tool for e in late)}")

    async def _resync_hub(self) -> None:
        ns = RENAME_FROM.split("__", 1)[0]
        argv = [*shlex.split(self.cfg.selfmcp_cmd), "upstream", "sync", ns]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            ok = await asyncio.wait_for(proc.wait(), timeout=60) == 0
        except (OSError, TimeoutError):
            ok = False
        if not ok:
            self._note_once("resync", f"`{' '.join(argv)}` failed: relying on the fixture's "
                            f"list_changed + {self.cfg.resync_wait_s:.0f} s wait to restore "
                            f"{RENAME_FROM} in the hub between live-update attempts")
            await asyncio.sleep(self.cfg.resync_wait_s)

    def _note_once(self, key: str, text: str) -> None:
        if key not in self._noted:
            self._noted.add(key)
            self.notes.append(text)

    # ------------------------------------------------------------------ main
    def cases(self) -> list[Case]:
        c = self.cfg
        scenarios = load_scenarios(c.scenarios_dir, suite=c.suite, only=c.only)
        cases = expand_cases(scenarios, c.langs)
        return cases[: c.limit] if c.limit else cases

    def plan(self) -> list[tuple[str, str, Case, int]]:
        out: list[tuple[str, str, Case, int]] = []
        for client in self.cfg.clients:
            for arm in self.cfg.arms:
                for case in self.cases():
                    if arm in case.scenario.arms:
                        out.extend((client, arm, case, i) for i in range(1, self.cfg.runs + 1))
        return out

    async def run(self) -> Report:
        self._validate()
        started = datetime.now(UTC).isoformat(timespec="seconds")
        cases = self.cases()
        if not cases:
            raise EvalConfigError("no scenarios selected")
        runs: list[CaseRun] = []
        ctx_tax: dict[str, int] = {}
        self._setup()
        try:
            for client in self.cfg.clients:
                runner = self._runner(client)
                mode = self.cfg.mode or runner.default_mode
                ok, why = runner.available()
                if not ok or self.cfg.dry_run:
                    reason = "dry run" if self.cfg.dry_run else why
                    if not ok:
                        self.notes.append(f"{client}: skipped — {why}")
                        if not self.cfg.dry_run:
                            self.skipped_clients.append(client)
                    for _, arm, case, i in [p for p in self.plan() if p[0] == client]:
                        runs.append(CaseRun(case.id, case.scenario.id, case.scenario.category,
                                            case.lang, arm, client, mode, runner.variant(), i,
                                            False, [], RunObservation(case.id, arm, client),
                                            target=case.scenario.target, skipped=reason))
                    continue
                for arm in self.cfg.arms:
                    if self.cfg.measure_context:
                        ctx_tax[f"{client}/{arm}/{mode}/{runner.variant()}"] = (
                            await self._context_tax(arm, runner, mode))
                    for case in cases:
                        if arm not in case.scenario.arms:
                            continue
                        for attempt in range(1, self.cfg.runs + 1):
                            runs.append(await self.run_case(runner, case, arm, attempt, mode))
                    await self._collect_late()
        finally:
            await self._teardown()
        groups = compute(runs)
        for key, tokens in ctx_tax.items():
            if key in groups and tokens >= 0:
                groups[key].values["context_tax_tokens"] = tokens
        rep = Report(self.run_id, self.cfg.suite, started,
                     datetime.now(UTC).isoformat(timespec="seconds"), self._settings(), runs,
                     groups, notes=self.notes)
        if self.cfg.fail_under:
            th = load_thresholds(self.cfg.fail_under)
            rep.thresholds_name = th.name
            rep.checks = evaluate_thresholds(th, groups, clients=self.cfg.clients)
        return rep

    def _runner(self, client: str) -> Runner:
        c = self.cfg
        if client == "claude-code":
            runner = make_runner(client, bin_path=c.claude_bin, tool_search=c.tool_search,
                                 bare=c.claude_bare, config_dir=c.claude_config_dir)
        elif client == "claude-web":
            runner = make_runner(client)  # stub: reports itself unavailable (B3)
        else:
            runner = make_runner(client, bin_path=c.codex_bin)
        if runner.available()[0] and not c.dry_run:
            self.notes.append(f"{client} isolation: {runner.isolation()}")
        return runner

    async def _context_tax(self, arm: str, runner: Runner, mode: str) -> int:
        try:
            servers = await self._servers(arm, runner, mode, f"{self.run_id}.context-tax",
                                          label=f"eval {runner.name} context-tax")
        except TokenError as exc:
            self.notes.append(f"context tax ({arm}) not measured: {exc}")
            return -1
        try:
            tax = await context_tax.measure(servers)
        finally:
            await self._revoke(servers)
        if tax.error:
            self.notes.append(f"context tax ({arm}) not measured: {tax.error}")
            return -1
        self.notes.append(f"context tax {runner.name}/{arm}/{mode}: {tax.tools} tools, "
                          f"~{tax.est_tokens} tokens (chars/4)")
        return tax.est_tokens

    def _settings(self) -> dict[str, Any]:
        c = self.cfg
        return {"clients": c.clients, "arms": c.arms, "runs": c.runs, "model": c.model,
                "mode": c.mode, "tool_search": c.tool_search, "mint_via": c.mint_via,
                "server_url": c.server_url, "db": bool(c.db_url), "langs": c.langs,
                "only": c.only}
