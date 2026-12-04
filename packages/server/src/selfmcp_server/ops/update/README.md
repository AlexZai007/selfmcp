# ops/update — the app's side of updates

Purpose: what the updater container needs from the app (ARCH §14.1, ADR 0076): the
maintenance flag MCP honours, health-gate grants issued by the old version, runner
stop/resume through the orchestrator, update history, the panel's link to the updater.

Interface:
- `MaintenanceGuard` (service `maintenance`): reads the `settings` row with a 2 s cache;
  `mcp_front` refuses tool calls with the retryable error while it is on.
- CLI `selfmcp ops maintenance on|off|status`, `health-prepare`, `health`,
  `health-cleanup`, `runners stop|resume`, `record-update` (JSON on stdin and stdout;
  the updater runs them with `docker compose exec`).
- `client.UpdaterClient` (`SELFMCP_UPDATER_URL`/`TOKEN`), `panel.UpdatesSource` for
  `/panel/updates`.

Test: `uv run pytest packages/server/tests/ops/update packages/server/tests/panel/test_updates_m6.py
packages/server/tests/mcp_front/test_maintenance_m6.py -q` (DB parts need
SELFMCP_TEST_DATABASE_URL).
