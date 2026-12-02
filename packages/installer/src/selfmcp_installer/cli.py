"""``selfmcp-install`` entry point (skeleton; WS7/M5 fill in the commands)."""

from __future__ import annotations

import typer

app = typer.Typer(name="selfmcp-install", no_args_is_help=True, add_completion=False)


@app.command()
def version() -> None:
    """Print the version."""
    from selfmcp_core import __version__

    typer.echo(__version__)


def main() -> None:
    app()
