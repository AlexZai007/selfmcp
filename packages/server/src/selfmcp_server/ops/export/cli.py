"""``selfmcp export`` and ``selfmcp import`` (ARCH §14.3; ADR 0075).

Secrets never go on the command line: the recovery phrase and the vault password come
from ``SELFMCP_RECOVERY_PHRASE`` / ``SELFMCP_VAULT_PASSWORD`` (pass them with
``docker compose run -e NAME``, value from the environment), from stdin with
``--secrets-stdin`` (phrase on line 1, password on line 2), or from a hidden prompt.
Both commands run as the database owner (``SELFMCP_EXPORT_DATABASE_URL``, else
``SELFMCP_DATABASE_URL``): vaultd's tables are not readable by the app role.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from selfmcp_core.contracts.bundle import BundleError
from selfmcp_core.settings import Settings

PHRASE_ENV = "SELFMCP_RECOVERY_PHRASE"
PASSWORD_ENV = "SELFMCP_VAULT_PASSWORD"  # noqa: S105 - env var name
DB_ENV = "SELFMCP_EXPORT_DATABASE_URL"


def _conninfo(settings: Settings) -> str:
    url = os.environ.get(DB_ENV)
    if url:
        return Settings(database_url=url).libpq_conninfo()  # type: ignore[arg-type]
    return settings.libpq_conninfo()


def _secrets(stdin: bool, want_password: bool, want_phrase: bool = True,
             ) -> tuple[str | None, str | None]:
    phrase, password = os.environ.get(PHRASE_ENV), os.environ.get(PASSWORD_ENV)
    if stdin:
        lines = sys.stdin.read().splitlines()
        phrase = phrase or (lines[0].strip() if lines else None)
        password = password or (lines[1] if len(lines) > 1 else None)
    if want_phrase and not phrase and sys.stdin.isatty():
        phrase = getpass.getpass("Recovery phrase (24 words): ")
    if want_password and not password and sys.stdin.isatty():
        password = getpass.getpass("Vault password: ")
    return phrase or None, (password or None) if want_password else None


def register(root: typer.Typer, settings: Settings) -> None:
    @root.command("export")
    def export_cmd(
        out: Annotated[Path, typer.Option("--out", help="Archive file to write")],
        with_password: Annotated[bool, typer.Option(
            help="Also let the vault password open the archive")] = False,
        secrets_stdin: Annotated[bool, typer.Option(
            help="Read the phrase (line 1) and password (line 2) from stdin")] = False,
    ) -> None:
        """Write this server's data to one encrypted file (stop the stack first)."""
        from selfmcp_server.ops.export.service import export_archive

        phrase, password = _secrets(secrets_stdin, with_password)
        if not phrase:
            typer.echo("error: the recovery phrase is required", err=True)
            raise typer.Exit(2)
        if with_password and not password:
            typer.echo("error: --with-password needs the vault password", err=True)
            raise typer.Exit(2)
        try:
            res = export_archive(settings, out, phrase=phrase, password=password,
                                 conninfo=_conninfo(settings))
        except (BundleError, OSError, psycopg.OperationalError) as exc:
            typer.echo(f"export failed: {exc}", err=True)
            raise typer.Exit(1) from None
        typer.echo(json.dumps(res.summary(), sort_keys=True))

    @root.command("import")
    def import_cmd(
        file: Annotated[Path, typer.Argument(help="Archive written by `selfmcp export`")],
        use_password: Annotated[bool, typer.Option(
            "--password", help="Open it with the vault password, not the phrase")] = False,
        secrets_stdin: Annotated[bool, typer.Option(
            help="Read the phrase (line 1) and password (line 2) from stdin")] = False,
    ) -> None:
        """Load an export into this fresh server (app, worker and vaultd stopped)."""
        from selfmcp_server.ops.export.service import import_archive

        phrase, password = _secrets(secrets_stdin, use_password, want_phrase=not use_password)
        if not phrase and not password:
            typer.echo("error: the recovery phrase or the vault password is required", err=True)
            raise typer.Exit(2)
        try:
            res = import_archive(settings, file, phrase=None if use_password else phrase,
                                 password=password, conninfo=_conninfo(settings))
        except (BundleError, OSError, psycopg.OperationalError) as exc:
            typer.echo(f"import failed: {exc}", err=True)
            raise typer.Exit(1) from None
        typer.echo(json.dumps(res.summary(), sort_keys=True))
        typer.echo("Next: start the stack; `selfmcp backup restore-keys` (password or recovery "
                   "phrase as JSON on stdin) unlocks the vault and installs the server keys; "
                   "run the change-hostname flow if the address changed; sign in every AI "
                   "client again (tokens never move). Do not run the old server again: "
                   "drafts open there were closed here (see the Inbox), but the old server "
                   "could still send them. The statistics choice came along "
                   f"({res.statistics!r}; an opt-out on either server wins).", err=True)
