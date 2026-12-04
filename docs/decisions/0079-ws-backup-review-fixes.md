# 0079 — WS-Backup review fixes: drafts after the snapshot, stale wrapped keys, restore race

Date: 2026-12-04. Status: accepted (done locally). Review of ADR 0078 (WS-Backup+Restore).
Touches ARCH §7.2, §14.2. Reads ADR 0041 #3, 0074 #4, 0078.

## Context
The review of ADR 0078 found: a draft sent after the last snapshot comes back `pending`
and could be approved again (the ledger only knows sends before the snapshot); a key file
made while the vault was locked was missing from `server.key.wrapped` while the backup
still said ok; the key keeper could wrap the fresh host's keys over the restored file
between unlock and unwrap; real installs never got the backup job; `make e2e-restore`
had never passed.

## Decisions
1. **Restore closes open drafts.** `selfmcp backup close-drafts` (run by the restore
   after the database is back, the app up and the proxy still stopped, before the keys)
   moves every `pending`/`sending` draft to `failed` / code `restored` and files one Inbox
   notice per draft (new topic `draft.restored`). Approving one is `DraftNotPending`, so
   it never reaches the upstream. The restore report lists them.
2. **Key-set fingerprint.** `wrap_keys` writes `secrets/server.key.wrapped.fp` (a hash of
   key names and of hashes of their values). `selfmcp backup plan` saves whether it equals
   the current key set (`secrets/backup-keys-state.json`); `record` stores an ok backup made with
   a stale set as `failed` (snapshot id kept, "unlock the vault once"), so `verified_at`
   is not set and the panel/status show it.
3. **No wrap during a restore.** `restore-keys` reads the restored wrapped file before
   unlocking, writes `secrets/restore.in-progress` (the keeper skips while it is under an
   hour old), unwraps from the bytes it read, and puts the restored file back. Every write
   of the wrapped file goes through a unique temporary name; a different previous file is
   kept as `server.key.wrapped.replaced-<time>-<rand>`.
4. **Provisioner places the job** when `images` names `backup`: `compose.backup.yaml`
   (now in the wheel), `SELFMCP_BACKUP_IMAGE`, `/usr/local/sbin/selfmcp-backup`, the four
   units (deploy folder set) and both timers enabled. The host script works without a
   `COMPOSE_FILE` and adds an optional `compose.backup.local.yaml` (e.g. a private CA).
   Without a backup image nothing is scheduled; `cleanup_allowed` now needs `verified_at`
   too (the installer gate already did), and the wizard no longer promises a backup.
5. **Runner `ls`** lists a snapshot's paths; the e2e asserts the only `secrets/` path is
   `server.key.wrapped` and no `*.key` is in the snapshot.
6. **Restore loads into a new database and swaps names** (found by the first
   `make e2e-restore` run): `pg_restore --clean` cannot drop the inherited keys of the
   partitioned `tool_call` in the fresh host's migrated database. The runner creates
   `<db>_restore_<time>`, loads the dump there (no `--clean`), then renames the fresh one
   to `<db>_pre_restore_<time>` (kept, reported) and the restored one to `<db>`. Migrate
   and `db-role` re-grant on the renamed database as before.
7. **Staging is reported, not removed**: the restore notes name `backup/staging/restore`
   and `.pre-restore-*` (and the kept database) for the owner to remove (no OS Trash on a
   server; nothing is deleted by code).

## Tests (2026-12-04)
Unit suites of runner, app side, installer restore + provisioner green; `make test-backup`
27 passed; `make e2e-restore` 1 passed (first full pass; it found #6 and a test bug);
`make ci-local` green. Docker space for the runs came from pruning dangling images and
untagging closed M4/M5 stand images no container used.

## Accepted risk
The dump holds `panel_session.csrf_secret` in plain, and panel sessions and OAuth token
hashes stay valid on the restored host (cookies and tokens themselves are not in the
backup; tokens are stored hashed). Since the wrapped key set is in the backup, someone
holding the backup, the restic password **and** the vault password (or phrase) can open
the vault's service class too; this widening was accepted in ADR 0074 #4.

## Not done here
The backup image in `deploy/release-images.json` (WS-Release; blocked on B8 publishing,
like the app image) and the panel backup screen (WS-Panel) stay open in the M6 row.

## Why
The ledger cannot know a send it never saw, so the only safe state for a restored open
draft is closed. A backup that cannot restore every key is not a backup to rely on, and
"ok" was a lie the cleanup gate would trust.
