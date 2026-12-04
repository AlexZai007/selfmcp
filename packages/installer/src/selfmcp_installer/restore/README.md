# selfmcp_installer.restore

Purpose: `selfmcp-install restore --host <new server> --from <restic repository>` (ARCH
§14.2, ADR 0074 #4, ADR 0078). A fresh server is provisioned like a new install, then the
backup is brought back over SSH in `RESTORE_ORDER`.

Interface:
- `target.parse_repository(repo)` -> `(kind, settings)`: the inverse of
  `BackupTarget.repository()`.
- `flow.HostRestore(remote, RestoreRequest).run()` -> `RestoreReport`: fetch + verify
  (backup runner, `restore-fetch`), stop, files, database (`pg_restore` as owner),
  migrate (app grants + vaultd `db-role`), drafts left open by the snapshot closed
  (`close-drafts`, ADR 0079), vault unlock + server keys
  (`selfmcp backup restore-keys` with the password or the recovery phrase), hostname,
  connectors (labelled volumes filled from the snapshot, `reinstall-connectors` against
  the pins), up, health.
- `run.restore_host(cfg, req)`: provision, then `HostRestore` on the key session.
- Secrets (target credentials, restic password, vault password or phrase) are read from
  the CLI's stdin as one JSON object and reach the server only on a command's stdin.
- Nothing on the new server is deleted: what the fresh stack made moves to
  `.pre-restore-<time>/`, replaced keys to `<name>.replaced-<time>`.

Test: `uv run pytest packages/installer/tests/restore -q` (fake remote);
the whole path: `make e2e-restore`.
