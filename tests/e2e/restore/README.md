# tests/e2e/restore

Purpose: `make e2e-restore` (PLAN M6 acceptance, ARCH §14.2, ADR 0078). Backup -> destroy
the fake VPS -> `selfmcp-install restore` steps onto a fresh one -> the vault unlocks with
the recovery phrase (restore) and the password (`restore-keys --relock`) -> vault
ciphertext, notes and git history intact -> fx-echo built again and equal to its pin, its
`backup: true` state volume back -> a draft sent before the backup is not sent again (send
ledger), one pending at backup time and sent after it is closed (ADR 0079) -> no plain key
in the snapshot -> owner signs in with TOTP -> the restored server backs up again.

Interface:
- `harness_restore.py`: a fake VPS of its own (project `selfmcp-e2erestore`, ports
  2282/8148/8503/15050, state in `build/e2e-restore/`), a local S3 (Versity S3 Gateway,
  HTTPS with a certificate and keys made at run time) on its own network that outlives the
  bed; owner setup through `/setup/api`; the provisioner places the job, timers and image.
- Secrets (owner password, recovery phrase, restic password, S3 keys) are made at run time
  and reach processes on stdin only.

Test: `make e2e-restore` (Docker with privileged containers, ~6 GB free).
`make e2e-restore-stop` stops the bed; the S3 container is removed at the end of a run.
