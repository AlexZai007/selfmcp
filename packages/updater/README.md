# selfmcp-updater

Purpose: the updater container (ARCH §14.1, §14.2): checks signed `release.json` daily,
applies it in maintenance mode (snapshot → pull → expand-only migrate → up → health gate),
rolls back without a DB restore (only a half-applied migration is restored, ADR 0081);
nightly restic backups (`backup/`, ADR 0078). Never updates itself. A healthy update is
recorded as installed in the same state save that enters `finishing` (crash-safe); a
history copy the app did not take is retried at the next check. Decisions: ADR 0074,
0076, 0081, 0084.

Interface:
- `driver.Updater` — check/apply/rollback/recover over the ADR 0074 ports.
- `compose` — the real ports on a server (`docker compose` in the stack folder, `psql`
  maintenance, `pg_dump`, migrate one-shot, `selfmcp ops ...` in the app container).
- `feed` (`https://` or `file://`), `store.FileUpdaterStore` (state file + run lock),
  `minisign` (real `ED` verify; test signer), `testing` (throwaway keys, `FakeAppOps`).
- `service` — daemon + token API (`/v1/state`, `/v1/check`, `/v1/apply-now`, `/v1/hold`).
- CLI `selfmcp-updater serve|init|status|check|apply-now|hold|resume|unmark|self-update`.
- Image `deploy/images/updater.Dockerfile`, overlay `deploy/compose.updater.yaml`.

Test: `uv run pytest packages/updater -q` (fakes in `selfmcp_core.testing.m6_fakes`);
`make e2e-update` on a fake VPS of its own.
