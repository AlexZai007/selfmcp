# 0080 — WS-Export+Stats review fixes: keys only wrapped, sections enforced, undo, drafts

Date: 2026-12-04. Status: accepted (done locally). Review of ADR 0075. Touches ARCH §14.3,
§12.2, `docs/TELEMETRY.md`. Reads ADR 0074 #4/#5, 0075, 0078, 0079.

## Context
The review of ADR 0075 found two majors (plain app keys in the archive; manifest entries
not tied to their section) and six minors (non-atomic import, drafts open on two servers,
the phrase unchecked without a phrase wrap, parallel statistics senders, the statistics
choice lost on a move, a stale wrapped key set exported).

## Decisions
1. **Keys travel only wrapped when a vault exists** (replaces ADR 0075 #3/#4 for that
   case). The `app_keys` section is written only when the source has no initialised vault
   (no VK exists to wrap them; protection = the archive's own encryption). With a vault,
   `secrets/server.key.wrapped` must exist and hold today's key set; the target keeps its
   own keys until `selfmcp backup restore-keys` installs the archived set (same path as a
   restore, ADR 0078). S24 holds: no key file in plain in an export of a vault server.
2. **Entries stay inside their section** (`contracts.bundle.section_holds`, checked by
   `ExportManifest.from_json`): folder sections need their prefix, one-file sections their
   exact name. Import also checks each `files` entry resolves under `<data>/files/`.
3. **Import checks first, then undoes on failure.** Table and column compatibility
   (`dbcopy.check_compatible`) runs before any file is touched. If anything fails after
   the files step, the database transaction rolls back, the archive copies we placed go
   back into staging and everything moved aside returns to its place.
4. **Open drafts are closed on import** (same as `close-drafts`, ADR 0079 #1): `pending`
   and `sending` become `failed` / code `restored` in the load transaction, with one
   `draft.restored` Inbox notice each (`body.moved = true`); listed in the summary. The
   next-steps text tells the owner not to run the old server again.
5. **A vault without a phrase wrap needs the password** on export (it is checked against
   `wrapped_vk`), so no archive is sealed by an unchecked phrase alone.
6. **One statistics sender at a time**: `ReportStore.exclusive()`, a Postgres
   `pg_try_advisory_lock` held around each tick (an `asyncio.Lock` in memory); a process
   that does not get it returns `busy`.
7. **The statistics choice travels** in the `settings` section (`settings.json`,
   `{"statistics": bool|null}`) and is merged into the target's setup state: an opt-out
   on either side wins, else a yes on either side, else none (nothing is sent). The
   previous state file is kept in `import-aside/<stamp>/setup/`.
8. **Stale wrapped keys are refused** (fingerprint of ADR 0079 #2), with "unlock the vault
   and run `selfmcp backup wrap-keys`". The e2e runs `wrap-keys` before the Cloud export.

## Rejected
None of the findings; for #7 carrying the choice was preferred over "ask again", because
the new server's setup is closed once the owner exists and would leave it unset forever.

## Why
The vault key is the one secret both unlock paths reach; sealing keys under it keeps an
export no weaker than a backup. A forged archive must not be able to write outside the
folders it claims, and a failed import must leave the fresh target as it was.

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/server/tests/ops/export packages/server/tests/telemetry packages/telemetry-relay packages/core/tests` (test DB) | 855 passed, 1 skipped (live account) |
| `make e2e-export-import` | 1 passed (4 min 29 s). The first run failed on the new stale-key check: Local A's first tool call made a key file after the test's `wrap-keys`, so a real export would have lost it; the test now wraps right before stopping |
| `make ci-local` | every test step green (unit native 4121 passed, unit Linux, integration); lint and typecheck fail only in WS-Updater/WS-Release files edited in parallel (`packages/updater`, `tools/release.py`, `tests/static/test_release_tool.py`) |
