# 0081 — Release and updater review fixes

Date: 2026-12-04. Status: accepted (done locally). Fixes the independent review of
WS-Release+Updater (ADR 0076). Changes ADR 0074 #3 (rollback rule, health checks, state
document) and ADR 0076 #4, #5, #8. Touches ARCH §14.1.

## Context
The review found a pre-update dump silently cut at 4 MiB, vaultd built from the app
Dockerfile in the release workflow, writes lost when a failed migration was "restored",
an empty `digests` table in every `release.json`, releases marked bad for good by
environmental failures, a lost hold, no freeze warning, stale optional pins after a
rollback and tag-pinned actions with seq from editable variables. While fixing the restore
rule one more hole showed up: after a release whose migration *succeeded* is rolled back,
the old version's `migrate` one-shot (run on every `up`) failed on the unknown revision, so
the rollback itself could not start the app.

## Decisions
1. **Dumps are streamed.** `pg_dump -Fc` writes straight into an `O_EXCL` 0600 file
   (`compose.run_stream`: stdout is an fd, nothing is buffered or capped; the updater has
   128 MiB). The file must start with `PGDMP` and `pg_restore --list` must read it back;
   otherwise it is renamed `*.dump.failed` (never deleted) and the run stops before
   anything changed. Restore streams the file into `pg_restore`'s stdin.
2. **No restore after a failed migration, unless it was half applied.** Alembic on
   Postgres runs the whole upgrade in one transaction (`env.py`, no
   `transaction_per_migration`), so a failed run leaves the old head. After a failed
   `migrate` the driver reads `alembic_version`: old or new head → plain rollback, every
   write since the snapshot kept (refresh-token rotations, sign-ins, panel changes, which
   maintenance does not block); any other or unreadable revision (a non-transactional step
   half done) → `restore_db` as before, accepting the loss of those writes. `migrate →
   rollback` is now a legal move. After a successful migration the head must equal the
   release's `migration_head`, else the run is refused (release fault, no restore: every
   revision it ran was checked expand-only). The old version's `migrate` one-shot skips
   Alembic when the database is at a revision it does not know (`migrate.unknown_revision`)
   and runs on the newer, expand-only schema.
3. **Marked bad on evidence.** `rollback_plan(run, release_fault=...)`: the driver passes
   true only when the health gate ran and failed, `up` failed with one of the stack's
   containers exited non-zero / restarting / unhealthy (`ComposeStack.failed_containers`),
   the migrations are not expand-only, or the head is wrong. Other failures after something
   changed (`migrate`, `up`, `health`, incl. an updater crash) are counted per seq
   (`UpdaterState.attempts`); at `MAX_ATTEMPTS = 3` the release is marked bad anyway, so a
   broken release does not take the server down every night. Failures before anything
   changed (disk, registry) never count. `selfmcp-updater unmark <seq>` clears both.
4. **vaultd in the health gate** (`vaultd` check): the old version records whether it
   reached vaultd and whether the server-key class was ready; the new one must reach it
   and be ready again if it was. Locked after a recreate is expected (the owner unlocks).
5. **Freeze is visible.** The state keeps `installed_expires_at` (moved forward by
   re-signed metadata of the installed seq) and `last_verified_at`; `frozen(now)` drives a
   panel warning and an "unreachable … updates are frozen" message. An Inbox topic waits
   for its contract change (ADR 0076 Open).
6. **Smaller fixes.** Every save in `check`/`apply` goes over the current state (a hold
   sent mid-check is kept). A rollback drops the `.env` pins of components only the failed
   release had (`StackControl.up(unpin=...)`). Pre-update dumps are plaintext copies of
   the database on the updater volume (0700/0600), outside the encrypted backups; their
   retention stays open for the owner (proposal: move a dump to the host's trash after
   three later successful updates; a server has no OS Trash, so "trash" is a folder the
   owner empties).
7. **Release step.** vaultd is built from `packages/vaultd/Dockerfile`; `backup` is built
   and pinned (`SELFMCP_BACKUP_IMAGE`, used by the next nightly run); `orchestrator` is not
   rebuilt, it gets the app digest. Every action is pinned by commit. `build --previous`
   takes the last published `release.json`: seq defaults to its seq + 1 and must be larger,
   the previous head is its `migration_head`, `min_from` may not pass its seq; variables
   only bootstrap the first release. `build --digests` fills the `digests` tables from
   what the app image ships (`/app/release-digests.json`, `{}` while no curated entry is
   resolved and reviewed, ADR 0058), so `release.json` says exactly what trust the image
   grants.

## Rejected
- Blocking `/oauth/token` and panel writes during maintenance: clients would be logged
  out by every update, which is what the health gate exists to prevent; not restoring is
  simpler and loses nothing.
- Restoring exact `.env` pins from a copy taken at run start: the installed release's
  images are the pins the installer wrote (`selfmcp-updater init`), so dropping only the
  added ones is exact without keeping a second `.env`.

## Open
- Dump retention (6), Inbox topics for "failed / rolled back / frozen" (contract change).
- The app image does not ship `/app/release-digests.json` yet (WS-Catalog, ADR 0058).
