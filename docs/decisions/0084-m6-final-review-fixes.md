# 0084 — M6 final review fixes: crash-safe install record, history copy retry, telemetry and export hardening

Date: 2026-12-04. Status: accepted (done locally). Fixes the M6 final review of the
integrated tree (ADR 0082). Touches ARCH §12.2, §14.1, §14.3; contract
`contracts.updater.UpdaterState` (new field `unrecorded`).

## Findings and decisions
1. **MAJOR — a crash after a healthy update lost the install record.** `Updater.apply`
   saved the run in `finishing`, then `done`, and only then the new `installed` release,
   its `expires_at`, the rotated `trusted_key` and the cleared attempt counter. A crash
   between those saves left the new images running with the old release recorded:
   `recover()` moved the run to `done` (or archived it) without touching `installed`, so
   the next check offered the same release again and a rotated key was never trusted.
   **Fix:** `_move` takes state changes saved in the same write; the save that enters
   `finishing` carries the whole install record, so there is no window. `recover()` is
   also idempotent for state files written by the old code: a `finishing` run whose
   install record is missing takes `installed` from the run (`to_version`, `to_seq`,
   `to_head`, `to_images`) and clears its attempts; expiry returns with the next verified
   metadata (the old key stays trusted, which is the safe side). A run left in `done` or
   `rolled_back` before it was archived is now copied to the history table and archived
   (it was archived without the copy). Tests inject a crash right after the `finishing`
   and the `done` saves, restart a fresh `Updater` on the same state, and check the
   installed seq, expiry, rotated key (the next release signed by the new key applies)
   and that nothing was rolled back.
2. **minor — the `update_run` copy was one best-effort exec.** Right after maintenance
   the app container may still be settling. **Fix:** `RECORD_TRIES = 3` with a short
   back-off; a run still not copied is kept in `UpdaterState.unrecorded` (state file, so it
   survives a restart) and sent again, one try each, at the start of every check. The app
   upserts by run id and files at most one Inbox notice per run (ADR 0082 #3), so a
   re-send is harmless. Ids no longer in the state file are dropped.
3. **minor — telemetry endpoint and relay.** The server refuses to start in prod with a
   `SELFMCP_TELEMETRY_ENDPOINT` that is not `https` with a host, or that carries
   credentials, a query or a fragment (`modules.telemetry.check_endpoint`). The relay
   process (`config_from_env`) refuses to start without a non-empty
   `SELFMCP_RELAY_ALLOW_LIST` (without it any catalog id passed the edge) and with a
   collector URL that is not https (plain http only to a loopback collector).
   `create_app(allow_list=None)` stays for tests.
4. **minor — export/import staging was world-readable under a default umask.** The plain
   database dump, notes bundle, wrapped keys and settings sat in `<data>/tmp/export-*` (and
   the extracted archive in `import-*`) with umask modes. **Fix:** the staging folder is
   created 0700 (and chmod-ed, whatever the umask); every staging file is created 0600
   with `O_EXCL` (`dbcopy.private_dir` / `open_private`), the notes bundle is chmod-ed
   after `git bundle create`. Subfolders keep umask modes on purpose (import moves some
   into the data folder) and are unreachable through the 0700 root. Test: export and
   import under `umask 0`, modes checked while staging is full.

## Not done
- The restore e2e minor of the same review: its text was not handed to this change;
  left for the next M6 follow-up.

## Results (2026-12-04)
See the commit message and PLAN Status (M6 row): `uv run pytest packages/updater` 71
passed; export/import against Postgres 30 passed; telemetry + relay 35 passed (3 DB
tests skipped without `SELFMCP_TEST_DATABASE_URL`, run in `make ci-local`); offline
inference (ADR 0083) 443 passed.
