"""SelfMCP updater (ARCH §14.1, §14.2; ADR 0074, ADR 0076).

``driver.Updater`` runs the signed-release check, the apply sequence and the rollback
over ports; ``compose`` holds the real ports (docker compose on the server), ``feed`` the
release feeds, ``store`` the state file, ``service`` the daemon and its API, ``cli`` the
``selfmcp-updater`` command, ``minisign`` the Ed25519 check, ``testing`` throwaway keys
and fakes. Restic backups are WS-Backup's.
"""

from __future__ import annotations

__version__ = "0.1.0.dev0"


def main() -> None:  # pragma: no cover - process entry
    from selfmcp_updater.cli import main as cli_main

    raise SystemExit(cli_main())
