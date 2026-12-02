# selfmcp-installer

Purpose: `selfmcp-install` — SSH provisioning (WS7 in M1), then wizard, scanners,
migration, client rewrite for macOS and Windows (M5).

State: skeleton from WS0 (package, dependencies, `version` command). Dependencies
pre-declared: `asyncssh`, `typer`, `httpx`, `pyyaml`, `selfmcp-core`.
Interface: `selfmcp_installer.cli:main`; `ssh/` and `provision/` are WS7's.
Test: `uv run pytest packages/installer -q` (on Linux, macOS and Windows).
