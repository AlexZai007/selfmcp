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
