# 0005 — WS0 foundation: layout, module registration, migrations

Date: 2026-12-03. Status: implemented by WS0 (M1). Touches PLAN M1 WS0 and ARCHITECTURE §1.1, §2, §16.

## Context
PLAN M1 lets ten workstreams build in parallel against WS0's contracts. A few mechanics
were not pinned down by PLAN/ARCHITECTURE; WS0 had to choose them before others start.

## Decisions
1. **Module registration without shared edits.** `selfmcp_server/app.py` holds a fixed list
   `DEFAULT_MODULES` (calllog, auth, catalog, tiering, modules.outbox, gateway, modules.notes,
   mcp_front). Each is imported if present and skipped if not; its `register(ctx: AppContext)`
   fills contract slots (`ctx.provide`), routes, mounts, CLI sub-apps, procrastinate tasks and
   hooks. A slot provided twice is an error. Consumers read slots lazily at request time.
   Rejected: entry points (would make every WS edit `pyproject.toml`/`uv.lock`).
2. **Fakes only by opt-in.** `SELFMCP_USE_FAKES=1` fills empty slots with
   `selfmcp_core.testing.fakes`; refused when `SELFMCP_ENV=prod` (`AutoOutbox` must never
   approve real sends).
3. **Event bus.** `PgEventBus` (LISTEN/NOTIFY, channels `selfmcp_<topic>`) is the default
   outside tests; `LocalEventBus` in tests/fakes. Prod therefore needs Postgres at startup.
4. **Migrations run on sync psycopg 3**, the app on asyncpg. Raw multi-statement SQL
   (plpgsql, procrastinate schema) runs through `migrate.exec_raw`. Downgrades raise.
5. **Procrastinate schema is vendored** (`migrations/sql/procrastinate_3.12.0.sql`) in
   revision `0002`, so the schema does not change with the installed library version.
   Upgrading procrastinate = a new revision applying its shipped migration files.
6. **`tool_call` partitions**: monthly UTC RANGE partitions created by
   `selfmcp_ensure_tool_call_partition(date)` (current + 2 months at migration time) plus a
   DEFAULT partition as a no-loss safety net. The call log module keeps creating months ahead
   so DEFAULT stays empty (Postgres refuses a new partition whose range has rows in DEFAULT).
7. **ADR 0004 in M1 contracts**, as optional trailing fields so PLAN-shaped code still
   works: `Principal.device_id`, `CallContext.device_id`/`client_family` properties,
   `CallRecord.device_id`/`principal_kind`; columns `client_connection.device_id`,
   `tool_call.device_id`, `tool_call.principal_kind`. No device table yet (design pass).
8. **Types PLAN referenced but did not define** are in contracts: `CatalogDiff`, `PinChange`,
   `UpstreamHealth`, `Draft`, `Approval`, `CallRecord` fields, `SecretError` family,
   `ToolResult.text()` helper.
9. **Workspace**: Python `>=3.12,<3.14`; `mcp` 2.3.0 verified on PyPI (matches `>=2.3,<3`).
   WS0 created skeleton `pyproject.toml`s for `installer` and `eval` with their M1
   dependencies so `uv.lock` is complete; WS7/WS8 own those packages from now on.
10. **Makefile** includes `mk/*.mk`; WS7 adds `fakevps-*`/`local-*` targets there instead of
    editing the root file. Test Postgres: `deploy/compose.test.yaml` on `127.0.0.1:55432`.
11. **Test layout**: pytest `--import-mode=importlib` (same test file names in several
    packages); mypy strict on sources, tests excluded. DB fixtures skip without
    `SELFMCP_TEST_DATABASE_URL`, fail if `SELFMCP_REQUIRE_DB=1` (CI).

## Consequences
- Adding a module = new package + `register()`; adding a new slot or table = WS0 change.
- `pgvector` and `pg_trgm` extensions are required (image `pgvector/pgvector:pg16`).
