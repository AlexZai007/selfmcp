# modules/telemetry (WS-Stats, M6)

Purpose: send the anonymous usage statistics: an hourly heartbeat and one daily report
(ARCH §12.2, S23; ADR 0074 #6, ADR 0075, ADR 0105). What is sent and why:
`docs/TELEMETRY.md`.

Interface:
- `register(ctx)`: an hourly loop (not under `SELFMCP_ENV=test` or fakes) calling
  `Reporter.tick()`; CLI `selfmcp telemetry show` (next payload and heartbeat, not stored
  or sent), `last` (verbatim), `rotate-id`; service slot `telemetry` = `TelemetryAdmin`
  for the panel's Advanced → Usage statistics screen.
- `Reporter.tick()`: off unless `stats_enabled(wizard choice, SELFMCP_TELEMETRY,
  endpoint)`; then the heartbeat when the last is ≥ 50 min old, and one payload per UTC
  day, stored in `stats_report` before sending (max 5 attempts a day); `store.exclusive()`
  (Postgres advisory lock) lets one process send at a time.
- `collect.py`: daily counts from `client_connection`, `tool_call` (24 h, no eval runs),
  `outbox`, `connector`; heartbeat counts of the last hour; `ALLOW_LIST` = curated ids.
- `store.py`: `PgReportStore`; `PgBeatStore` (install id and last heartbeat in `settings`).
- Settings `SELFMCP_TELEMETRY_ENDPOINT` (default `https://selfmcp.dev`, empty = off),
  `_HOST_OS` (Local mode), `_TENANT` (SelfMCP Cloud tenants), `_INTERVAL_S`, `_TIMEOUT_S`.

Test: `uv run pytest packages/server/tests/telemetry -q` (snapshots, send rule; DB tests
need `SELFMCP_TEST_DATABASE_URL`); collector: `uv run pytest packages/telemetry-relay`.
