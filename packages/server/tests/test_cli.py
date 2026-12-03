import typer
from typer.testing import CliRunner

from selfmcp_core import __version__
from selfmcp_server.cli import build_cli

runner = CliRunner()


def test_version_and_help(settings):
    cli = build_cli(settings)
    r = runner.invoke(cli, ["version"])
    assert r.exit_code == 0 and __version__ in r.output
    r = runner.invoke(cli, ["db", "--help"])
    assert r.exit_code == 0 and "upgrade" in r.output and "check" in r.output


def test_module_cli_attached(settings, monkeypatch):
    sub = typer.Typer()

    @sub.command()
    def create(label: str) -> None:
        typer.echo(f"created {label}")

    def stats() -> None:
        typer.echo("stats ok")

    def register(ctx):
        ctx.add_cli(sub, "token")
        ctx.add_cli_command(stats, "stats")

    import selfmcp_server.app as app_mod

    monkeypatch.setattr(app_mod, "DEFAULT_MODULES", (register,))
    cli = build_cli(settings)
    assert runner.invoke(cli, ["token", "create", "x"]).output.strip() == "created x"
    assert runner.invoke(cli, ["stats"]).output.strip() == "stats ok"


def test_serve_refuses_two_workers_without_sticky_sessions(settings, monkeypatch):
    """F3: ``serve --workers 2`` goes through ``check_process_model`` before uvicorn."""
    import uvicorn

    monkeypatch.delenv("SELFMCP_STICKY_SESSIONS", raising=False)
    started: list[int] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append(kw["workers"]))
    cli = build_cli(settings)
    r = runner.invoke(cli, ["serve", "--workers", "2"])
    assert r.exit_code == 2 and started == []
    monkeypatch.setenv("SELFMCP_WEB_WORKERS", "1")
    r = runner.invoke(cli, ["serve", "--workers", "1"])
    assert r.exit_code == 0 and started == [1]
