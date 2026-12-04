# modules/telemetry (WS-Stats, M6)

Purpose: send the minimal usage statistics once a day through the relay (ARCH §12.2, S23;
ADR 0074 #6, ADR 0075). What is sent and why: `docs/TELEMETRY.md`.

Interface:
- `register(ctx)`: an hourly loop (not under `SELFMCP_ENV=test` or fakes) calling
  `Reporter.tick()`; CLI `selfmcp telemetry show` (today's payload, not stored or sent) and
  `selfmcp telemetry last` (last stored payload, verbatim).
- `Reporter.tick()`: off unless `stats_enabled(wizard choice, SELFMCP_TELEMETRY,
  endpoint)`; then one payload per UTC day, stored in `stats_report` before sending; a
  retry sends the same bytes (max 5 attempts a day); `store.exclusive()` (Postgres
  advisory lock) lets one process send at a time.
- `collect.py`: counts from `client_connection`, `tool_call` (24 h, no eval runs),
  `outbox`, `connector`; `ALLOW_LIST` = the curated catalog ids.
- The wizard choice is `statistics` in `<data>/setup/state.json` (setup API).
- Settings `SELFMCP_TELEMETRY_ENDPOINT` (none hosted yet, ADR 0002 Q4),
  `SELFMCP_TELEMETRY_HOST_OS` (Local mode), `_INTERVAL_S`, `_TIMEOUT_S`.

Test: `uv run pytest packages/server/tests/telemetry -q` (payload snapshot, send rule;
DB tests need `SELFMCP_TEST_DATABASE_URL`); relay: `uv run pytest packages/telemetry-relay`.
