# selfmcp_server.ops.backup

Purpose: the app side of backups and restore (ARCH §14.2, ADR 0074 #4, ADR 0078). The
runner (restic, `pg_dump`) is `selfmcp_updater.backup`; the restore driver is
`selfmcp_installer.restore`.

Interface (`selfmcp backup ...`, in the app container):
- `plan --json`: target + credentials (unsealed from the setup state) + restic password +
  `backup: true` connector volumes + version + head; only ever piped to the runner's stdin.
  `plan --volumes`: the `-v` mounts the runner needs (no secrets).
- `record` (runner result on stdin) -> `backup_run`; an ok backup sets the setup state's
  `verified_at` (the installer's verify phase); a stale wrapped key set (fingerprint in
  `server.key.wrapped.fp`) records it `failed`. `status`: last backup / check.
- `wrap-keys`: vaultd's `server.key` + `secrets/*.key` sealed under VK into
  `secrets/server.key.wrapped` (`keys.wrap_keys`). `KeyWrapKeeper` (app process) re-wraps
  whenever the vault is unlocked and the key set changed.
- `restore-keys`: unlock with `{"password"}` or `{"recovery_phrase"}` on stdin, then
  `unwrap_server_key`: vaultd installs its key, the app keys are written (a different
  existing file is renamed `<name>.replaced-<time>`, never deleted; the keeper pauses on
  `secrets/restore.in-progress`). `close-drafts`: drafts left open by the snapshot closed.
- `panel.BackupsSource` + `view`: the panel's read-only Backups screen (ADR 0082).
- `reinstall-connectors`: every local-source instance built again from its restored source;
  a digest other than the pin holds it behind an update proposal.

Test: `uv run pytest packages/server/tests/ops/backup -q`; the whole path:
`make e2e-restore`.
