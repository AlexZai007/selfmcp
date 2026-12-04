# selfmcp_updater.backup

Purpose: restic backups and the data side of a restore (ARCH §14.2, ADR 0074 #4, ADR 0078).
Runs in its own one-shot image (`deploy/images/backup.Dockerfile`: restic, `pg_dump` 16).
Scheduled by `deploy/host/selfmcp-backup.sh` and its timers (02:30 nightly, weekly
check), placed by the provisioner when a backup image is configured (ADR 0079).

Interface:
- `plan.BackupPlan`: target + credentials + restic password + `backup: true` volumes, read
  from **stdin** (`selfmcp backup plan --json` in the app prints it). Credentials reach
  restic only as its own environment; nothing secret is ever an argument.
- `restic.ResticRepo` (`BackupRepo`), `pg.PgDumpCli` (`PgDumper`).
- `job.run_backup` / `job.run_check` -> `BackupRun` (scrubbed error): dump, sources of
  `BACKUP_SOURCES` (missing required -> failed run), volumes at
  `connectors/volumes/<instance>/<name>` + `backup/volumes.json`, tags, 7/4/6 forget.
- `restore`: `fetch` (into `backup/staging/restore`), `verify` (dump and wrapped key
  present, head known to this release), `place_files`, `fill_volumes`, `restore_database`.
  Nothing is deleted: what is in the way moves to `.pre-restore-<time>/`.
- CLI: `python -m selfmcp_updater.backup backup|check|snapshots|ls|restore-fetch|
  restore-files|restore-volumes|restore-db` (one JSON object on stdout).

Test: `uv run pytest packages/updater/tests/backup -q` (fakes + a real restic when the
binary is on PATH); `make test-backup` (runner image: real restic, pg_dump, local S3);
`make e2e-restore` (fresh fake VPS -> backup -> destroy -> restore).
