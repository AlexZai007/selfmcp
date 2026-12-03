# Connectors

Purpose: every service is a connector (ADR 0003, 0017). Each folder is a complete
connector: `selfmcp.connector.yaml`, its own `pyproject.toml` + `uv.lock` (or
`package.json` + `package-lock.json`), `src/`, tests and a README. Not uv workspace
members: they are built in the install container from their own lock.

- `mail/` — first-party mail (IMAP/SMTP), M2a.
- `telegram/` — first-party Telegram (user account + optional notification bot), M2b;
  own targets in `mk/telegram.mk` (its Telethon test runs in the connector's own env).
- `_templates/{python,node}` — starting points for user/AI connectors (M4 scaffolder).
- `_fixtures/` — test-only connectors used by core tests (see its README).

Rules: import only `selfmcp_connector_sdk`, `mcp` and declared dependencies (checked by
`tests/test_manifests.py`); trust is never declared in a manifest; synthetic values only.

Test: `uv run pytest connectors -q` from the repo root (`conftest.py` puts each `src` on
`sys.path`; runtime deps come from the root `connectors` dependency group).
