"""``selfmcp-eval`` CLI: run suites, serve the ``catalog300`` fixture, inspect scenarios."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Annotated

import typer

from selfmcp_eval.fixture.catalog import SEND_TOOLS, Catalog

app = typer.Typer(name="selfmcp-eval", no_args_is_help=True, add_completion=False,
                  help="SelfMCP model-UX eval harness.")
fixture_app = typer.Typer(no_args_is_help=True, help="The catalog300 fixture upstream.")
app.add_typer(fixture_app, name="fixture")

FIXTURE_DATA = Path(__file__).parent / "fixture" / "data"


@app.command()
def version() -> None:
    """Print the version."""
    from selfmcp_core import __version__

    typer.echo(__version__)


@app.command()
def run(
    suite: Annotated[str, typer.Option(help="Scenario suite")] = "m1",
    client: Annotated[list[str] | None, typer.Option(help="claude-code and/or codex")] = None,
    runs: Annotated[int, typer.Option(help="Runs per case")] = 3,
    server: Annotated[str | None, typer.Option(envvar="SELFMCP_URL",
                                               help="Hub MCP endpoint (…/mcp)")] = None,
    arm: Annotated[str, typer.Option(help="hub, baseline or both")] = "hub",
    fixture_url: Annotated[str | None, typer.Option(
        envvar="SELFMCP_EVAL_FIXTURE_URL", help="Running catalog300 fixture")] = None,
    db_url: Annotated[str | None, typer.Option(
        envvar="SELFMCP_DATABASE_URL", help="Hub Postgres (ground truth, db tokens)")] = None,
    mint_via: Annotated[str, typer.Option(help="How eval tokens are made: cli, db or env")] = "cli",
    selfmcp_cmd: Annotated[str, typer.Option(help="Command for `token create`")] = "selfmcp",
    mode: Annotated[str | None, typer.Option(help="full or compact (default per client)")]
    = None,
    tool_search: Annotated[bool, typer.Option(help="Claude Code tool search")] = True,
    model: Annotated[str | None, typer.Option(help="Model passed to the client")] = None,
    lang: Annotated[list[str] | None, typer.Option(help="en and/or ru")] = None,
    scenario: Annotated[list[str] | None, typer.Option(help="Only these scenario ids")]
    = None,
    limit: Annotated[int | None, typer.Option(help="At most N cases")] = None,
    scenarios_dir: Annotated[Path, typer.Option()] = Path("tests/eval/scenarios"),
    out: Annotated[Path, typer.Option(help="Output directory")] = Path("eval-out"),
    timeout: Annotated[int | None, typer.Option(help="Per-run timeout, seconds")] = None,
    max_budget_usd: Annotated[float | None, typer.Option(help="Per-run budget cap")] = None,
    fail_under: Annotated[Path | None, typer.Option(help="Thresholds YAML")] = None,
    context_tax: Annotated[bool, typer.Option(help="Measure tools/list size")] = True,
    claude_bin: Annotated[str | None, typer.Option()] = None,
    claude_bare: Annotated[bool, typer.Option(
        help="claude --bare: no user memory/hooks; needs ANTHROPIC_API_KEY")] = False,
    claude_config_dir: Annotated[str | None, typer.Option(
        help="CLAUDE_CONFIG_DIR for the runs (a clean, logged-in config dir)")] = None,
    codex_bin: Annotated[str | None, typer.Option()] = None,
    dry_run: Annotated[bool, typer.Option(help="Plan only, run nothing")] = False,
    allow_skip: Annotated[bool, typer.Option(
        help="Exit 0 even if a requested client was not installed (skipped)")] = False,
    fixture_control_token: Annotated[str | None, typer.Option(
        envvar="SELFMCP_EVAL_CONTROL_TOKEN",
        help="Control token of a fixture served off loopback")] = None,
) -> None:
    """Run a suite and write eval-report.md / eval-report.json."""
    from selfmcp_eval.harness import EvalConfig, EvalConfigError, Harness
    from selfmcp_eval.report import write_report
    from selfmcp_eval.thresholds import failed

    arms = ["hub", "baseline"] if arm == "both" else [arm]
    cfg = EvalConfig(
        suite=suite, scenarios_dir=scenarios_dir, clients=client or ["claude-code"],
        arms=arms, runs=runs, server_url=server, fixture_url=fixture_url, db_url=db_url,
        mint_via=mint_via, selfmcp_cmd=selfmcp_cmd, mode=mode,
        tool_search=tool_search, model=model, langs=lang, only=scenario, limit=limit,
        out_dir=out, timeout_s=timeout, max_budget_usd=max_budget_usd, fail_under=fail_under,
        measure_context=context_tax and not dry_run, claude_bin=claude_bin,
        codex_bin=codex_bin, dry_run=dry_run, claude_bare=claude_bare,
        claude_config_dir=claude_config_dir, fixture_control_token=fixture_control_token)
    harness = Harness(cfg)
    if dry_run:
        for c, a, case, i in harness.plan():
            typer.echo(f"{c}\t{a}\t{case.id}\t#{i}")
    try:
        rep = asyncio.run(harness.run())
    except EvalConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    md, js = write_report(rep, out)
    typer.echo(f"report: {md}\njson:   {js}")
    if rep.checks and failed(rep.checks):
        typer.echo("thresholds: FAIL", err=True)
        raise typer.Exit(1)
    if harness.skipped_clients and not allow_skip:
        typer.echo(f"skipped clients: {', '.join(harness.skipped_clients)} "
                   "(not installed; use --allow-skip to accept)", err=True)
        raise typer.Exit(3)


@app.command()
def scenarios(
    scenarios_dir: Annotated[Path, typer.Option()] = Path("tests/eval/scenarios"),
    suite: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Validate and list scenarios."""
    from selfmcp_eval.scenarios import ScenarioError, expand_cases, load_scenarios

    try:
        found = load_scenarios(scenarios_dir, suite=suite)
    except ScenarioError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from exc
    for case in expand_cases(found):
        typer.echo(f"{case.scenario.category}\t{case.id}\t{','.join(case.scenario.arms)}")
    typer.echo(f"{len(found)} scenarios")


@fixture_app.command("serve")
def fixture_serve(
    host: Annotated[str, typer.Option(help="Bind address (keep loopback)")] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8766,
    slow_seconds: Annotated[float, typer.Option(help="Duration of the slow tool")] = 90.0,
    allow_any_host: Annotated[bool, typer.Option(
        help="Disable Host checks (hub in Docker reaching the host)")] = False,
    control_token: Annotated[str | None, typer.Option(
        envvar="SELFMCP_EVAL_CONTROL_TOKEN",
        help="Require this token on /_control/* (mandatory off loopback)")] = None,
) -> None:
    """Serve catalog300: one MCP endpoint per service at /<ns>/mcp."""
    import uvicorn

    from selfmcp_eval.fixture.catalog import build_catalog
    from selfmcp_eval.fixture.server import FixtureState, create_fixture_app, is_loopback

    if not is_loopback(host) and not control_token:
        typer.echo(f"error: --host {host} is not loopback: the unauthenticated control "
                   "routes would be reachable. Set --control-token (or "
                   "SELFMCP_EVAL_CONTROL_TOKEN) and pass the same token to `run`.", err=True)
        raise typer.Exit(2)
    state = FixtureState(build_catalog(), slow_seconds=slow_seconds)
    application = create_fixture_app(state, allow_any_host=allow_any_host,
                                     control_token=control_token)
    typer.echo(f"catalog300: {len(state.catalog.tools)} tools in "
               f"{len(state.catalog.services)} services on http://{host}:{port}")
    uvicorn.run(application, host=host, port=port, log_level="warning")


@fixture_app.command("hub-commands")
def fixture_hub_commands(
    url: Annotated[str, typer.Option(help="Fixture base URL as the hub reaches it")]
    = "http://127.0.0.1:8766",
    selfmcp_cmd: Annotated[str, typer.Option()] = "selfmcp",
    effects: Annotated[bool, typer.Option(
        help="Declare read/write per tool (else every tool is 'send' = drafts)")] = True,
    declare_sends: Annotated[bool, typer.Option(
        help="Also declare the send tools explicitly (separate variant; by default they "
             "stay unclassified to test the gateway's 'unclassified = send' rule)")] = False,
) -> None:
    """Print `selfmcp upstream add-remote` lines registering every fixture service."""
    from selfmcp_eval.fixture.catalog import build_catalog

    for line in hub_commands(build_catalog(), url, selfmcp_cmd, effects=effects,
                             declare_sends=declare_sends):
        typer.echo(line)


def hub_commands(catalog: Catalog, url: str, selfmcp_cmd: str = "selfmcp", *,
                 effects: bool = True, declare_sends: bool = False) -> list[str]:
    """The send tools (``SEND_TOOLS``, no annotations) are left out of every effect flag
    unless ``declare_sends``: the send trap must reach the hub unclassified (ARCH §4.4,
    §17.4) so a regression of the "unclassified = send" default is caught."""
    base = url.rstrip("/")
    emap = catalog.effects_map()
    out = []
    for svc in catalog.services:
        parts = [selfmcp_cmd, "upstream", "add-remote", "--ns", svc.namespace,
                 "--url", f"{base}/{svc.namespace}/mcp"]
        if effects:
            for effect in ("read", "write", "send"):
                for name in emap[svc.namespace][effect]:
                    if effect == "send" and not declare_sends:
                        continue
                    if f"{svc.namespace}__{name}" in SEND_TOOLS and not declare_sends:
                        continue
                    parts += [f"--{effect}", name]
        parts += [x for t in svc.tools if t.long_running for x in ("--long-running", t.name)]
        out.append(" ".join(parts))
    return out


@fixture_app.command("effects")
def fixture_effects() -> None:
    """Print the catalog300 effects map (read/write/send per service) as JSON."""
    from selfmcp_eval.fixture.catalog import build_catalog

    typer.echo(json.dumps(build_catalog().effects_map(), indent=2))


@fixture_app.command("install-profile")
def fixture_install_profile(
    data_dir: Annotated[Path, typer.Option(envvar="SELFMCP_DATA_DIR",
                                           help="Hub data dir (profile goes to <dir>/profile)")],
    force: Annotated[bool, typer.Option(
        help="Move an existing profile dir aside (profile.bak-<time>) first")] = False,
) -> None:
    """Copy the fixture profile (3 facts + 1 skill) into a hub data dir."""
    import time

    target = data_dir / "profile"
    if target.exists() and any(target.iterdir()):
        if not force:
            typer.echo(f"error: {target} is not empty (use --force on a test hub only)",
                       err=True)
            raise typer.Exit(2)
        backup = target.with_name(f"profile.bak-{int(time.time())}")
        target.rename(backup)  # never delete: keep the old profile next to it
        typer.echo(f"existing profile moved to {backup}")
    target.mkdir(parents=True, exist_ok=True)
    src = FIXTURE_DATA / "profile"
    for item in src.rglob("*"):
        if item.is_file():
            dest = target / item.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)
    typer.echo(f"fixture profile installed in {target}")


def main() -> None:
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    app()
