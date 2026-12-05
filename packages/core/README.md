# selfmcp-core

Shared foundation used by every other package. Owned by WS0; others request changes.

- `settings.py` — `Settings` (pydantic-settings, `SELFMCP_*` env). Module-specific knobs go in
  the module's own `BaseSettings` with `env_prefix="SELFMCP_<MODULE>_"`.
- `contracts/` — Protocols + dataclasses (PLAN M1 Interfaces, M2a WS-C0): the parallel-build seam.
- `connectors/` — (M2a WS-C1) manifest model, trust, `server.json` import, offline inference.
- `db/` — async engine, ORM models, Alembic chain (expand-only).
- `netdeny.py` — the one outbound deny list (orchestrator CIDRs, egress proxy, CIMD) and
  host-rule check; standard library only, so images install core with `--no-deps` (ADR 0031).
- `scrub.py` — single scrub layer for every persisted/logged string.
- `vault_secrets.py` — `VaultSecrets`: `SecretResolver` + `SecretSink` over any vaultd client (M3).
- `events.py` — `LocalEventBus` (one process), `PgEventBus` (LISTEN/NOTIFY across workers).
- `logging.py` — JSON logger with field allow-list, scrubbed.
- `brand.py` — the one SelfMCP mark: inline header, favicon data URI, `brand_page()` for
  standalone pages, MCP `serverInfo.icons` (panel `static/icon.svg` must equal `ICON_SVG`).
- `ids.py`, `clock.py` — prefixed ids, injectable clock (`FrozenClock` for tests).
- `testing/` — fakes for every contract + shared pytest fixtures.

Test: `uv run pytest packages/core -q` (DB tests: `make test-db`).
