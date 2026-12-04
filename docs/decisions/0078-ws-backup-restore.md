# 0078 — M6 WS-Backup: restic runner, server keys under VK, `selfmcp-install restore`

Date: 2026-12-04. Status: accepted (done locally). Implements PLAN M6 "restic backups ...
+ `restic check`; `selfmcp-install restore`" on the ADR 0074 #4 contracts. Touches ARCH
§6.2, §14.2, §17. Reads ADR 0041 #3, 0046, 0070, 0071, 0074.

## Context
ADR 0074 fixed what a backup holds and the restore order, but not who runs restic, how
the server keys survive a restore to a fresh host, or how the installer brings a backup
back. A fresh host has its own vaultd `server.key` (vault-keys volume) and its own app
keys (`<data>/secrets/*.key`: the owner's authenticator secret, the setup choices, the
outbox, files and call-log keys are sealed with them). Without the old keys a restored
server opens neither the vault's service class nor the owner's TOTP or the backup target.

## Decisions
1. **Runner** = `python -m selfmcp_updater.backup` in its own one-shot image
   (`deploy/images/backup.Dockerfile`: restic from Debian, `pg_dump`/`pg_restore` 16 from
   PGDG). It is not the app (no restic, no owner DB role there) and not a long-running
   service. The plan (target, credentials, restic password, volumes, version, head) comes
   on **stdin** from `selfmcp backup plan --json`; restic gets credentials only as
   environment variables of its own subprocess; results are one scrubbed JSON object.
   `pg_dump -Fc` as the database owner; restore `--clean --if-exists --no-owner
   --no-privileges --single-transaction`, then the migrate one-shot and vaultd `db-role`
   give the roles their grants back.
2. **Server keys**: new vaultd RPCs `wrap_server_key(app_keys)` / `unwrap_server_key
   (wrapped)` (role app, vault unlocked). One file `secrets/server.key.wrapped` holds
   vaultd's `server.key` and the app's `secrets/*.key`, sealed with VK (AAD
   `server_key_backup|v1`). Unwrap checks the key opens `wrapped_sk` before vaultd writes
   it (old file renamed `server.key.replaced-<time>`), then the service class is ready
   without a restart. The app re-wraps whenever the vault is unlocked and the key set
   changed (`KeyWrapKeeper`), and on demand (`selfmcp backup wrap-keys`, run by the job).
   Plain keys are in `NEVER_BACKED_UP` and refused by the runner.
3. **Sources**: `setup` (backup target, sealed) and `notes_git` added; `skills`,
   `profile`, `config` optional (absent on a fresh server). `outbox/sent` is created by
   the plan so an empty ledger is valid. Connector volumes are mounted by the job under
   `connectors/volumes/<instance>/<name>` with a `backup/volumes.json` index.
4. **Schedule**: `deploy/host/selfmcp-backup.sh` + `selfmcp-backup.timer` (02:30) and
   `selfmcp-backup-check.timer` (weekly), via the `compose.backup.yaml` one-shot on the
   `core` + `edge` networks. Every run is recorded in `backup_run`; an ok backup sets the
   setup state's `verified_at`.
5. **Restore** (`selfmcp_installer.restore`): provision a fresh server like a new install,
   then over the admin SSH key: `restore-fetch` (staging + verify: dump and wrapped keys
   present, migration head known), stop all but Postgres, place files (whatever the fresh
   stack made moves to `.pre-restore-<time>/`, nothing is deleted), `pg_restore`, migrate
   + `db-role`, `selfmcp backup restore-keys` (password **or** recovery phrase on stdin),
   connector volumes created with the orchestrator's labels and filled, every local
   connector built again and compared with its pin (`retry_install`; a different digest
   holds it behind an update proposal), `up`, health. The new server keeps its own
   hostname; clients sign in again if it changed (reported).
6. **Tests**: unit (fakes) for runner, app side, installer flow; `make test-backup`
   (restic + Postgres 16 + Versity S3 Gateway over HTTPS); `make e2e-restore` (fake VPS).

## Why
VK is the one secret reachable from both the password and the phrase, and the server no
longer has the phrase after setup (ADR 0074 #4), so sealing keys under VK is the only way
both unlock paths restore a working server. Keeping restic out of the app keeps the app
image and role small; stdin-only secrets keep them off command lines and `docker inspect`.

## Shared changes (outside WS-Backup)
`contracts/vault.py` (two RPCs), `contracts/backups.py` (sources), `testing/m3_fakes.py`
(fake wrap), `server/app.py` (`DEFAULT_MODULES`). Provisioner still to place
`compose.backup.yaml`, the host script and timers, and `SELFMCP_BACKUP_IMAGE`; panel
backup screen (WS-Panel) reads `selfmcp_server.ops.backup.service.history/summarize`.

## Review fixes
See [ADR 0079](0079-ws-backup-review-fixes.md): restore closes drafts left open by the
snapshot, a stale wrapped key set fails the backup, no key wrap during a restore, the
provisioner places the job, accepted risks (CSRF secrets and sessions in the dump, the
service class reachable with backup + vault password).
