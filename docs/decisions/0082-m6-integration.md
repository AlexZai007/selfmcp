# 0082 — M6 integration: updater and ops overlays in the installer, update notices, Backups screen

Date: 2026-12-04. Status: accepted (done locally). Integrates WS-M6-0 (ADR 0074),
WS-Export + WS-Stats (ADR 0075, review fixes 0080), WS-Release + WS-Updater (ADR 0076,
review fixes 0081) and WS-Backup (ADR 0078, review fixes 0079). Touches ARCH §14.1, §14.2.
Number 0077 was never used (the workstreams skipped it); it stays free.

## Context
Each workstream left wiring that belonged to another one: the installer did not ship the
updater overlay, its token or the export/import overlay; ADR 0076/0081 left Inbox topics for
a failed or rolled-back update open as a contract change; the panel had no Backups screen
(the M6 deliverable lists "panel update/backup screens"); `notes.index_marker` was filtered
only inside the export module instead of the shared `SETTINGS_NOT_EXPORTED`.

## Decisions
1. **Updater in the provisioner, image-gated.** As with `backup` (ADR 0079), an image named
   `updater` turns it on: `compose.updater.yaml` is written and appended to `COMPOSE_FILE`;
   `.env` gets `SELFMCP_UPDATER_IMAGE`, `SELFMCP_UPDATER_FEED` (new config field
   `updater_feed`, https only in prod, needs the image) and `SELFMCP_STACK_DIR` (the deploy
   folder, so the overlay's same-path mount matches); `SELFMCP_UPDATER_TOKEN` (48 hex) is
   generated once and kept on re-runs like the other secrets. `selfmcp-updater init` is not
   run: it needs a published signed `release.json` (B8). Without a feed the updater runs,
   reports "unreachable" and applies nothing. No image = nothing changes (today's default).
2. **`compose.ops.yaml` always ships** next to `compose.yaml` (Cloud: deploy files; Local:
   the wheel bundle, `force-include` together with `compose.updater.yaml`). It is never in
   `COMPOSE_FILE`; export/import pass it with `-f` (ADR 0075).
3. **Update notices.** `InboxTopic` gains `update.rolled_back` and `update.failed`. When the
   updater records a finished run (`selfmcp ops record-update`) whose outcome is not
   `done`, the same transaction files one notice per run id (dedupe key `update:<id>`,
   checked across statuses, so a re-send never files a second one). The body holds run id,
   versions, seq and failed phase, never the error text (the Updates screen shows the
   scrubbed error). A "frozen" notice stays open: the updater only reports freeze through
   its state (panel warning, ADR 0081 #5).
4. **Backups screen, read-only.** `/panel/backups` (nav after Updates) shows the target
   kind (never the sealed credentials), the last successful backup (`backup_run` or the
   setup state's `verified_at`), the weekly check and the last 20 runs with scrubbed errors;
   it warns when no target is set, backups are off, none succeeded yet, none in 48 h, or the
   last one failed. Backups run from the host timer and restores from
   `selfmcp-install restore`, so the screen has no buttons.
5. **`notes.index_marker` joins `SETTINGS_NOT_EXPORTED`** (contract), the module-local copy
   is gone.

## Rejected
- Running `selfmcp-updater init` from the installer with a release built at install time:
  it would trust a key and metadata the owner never received from a release, the opposite
  of the offline signing chain.
- A "backup now" button: the job runs on the host (systemd timer, restic in its own image);
  starting it from the app would need a host-side channel that does not exist.

## Results on the integrated tree (2026-12-04)
| Check | Result |
|---|---|
| `make ci-local` | all run steps green: lint, mypy 488 files, licences, static, db check, unit native 4129 passed / 20 skipped, unit Linux 4119 / 30 skipped, integration 120 passed / 2 skipped (backup runner: set by `make test-backup`; host rules: fake VPS), tg 81; Windows not run (B1/B7) |
| `make e2e-update` | 8 passed (good update applies; bad one rolls back with writes and logins kept and the service connector running; failed migration keeps writes made during maintenance; rollback onto a newer schema; downgrade, expired, tampered, marked-bad refused) |
| `make e2e-restore` | 1 passed (backup -> destroy fake VPS -> restore; phrase and password unlock, notes/history, connector from its pin + volume, no resend before or after the snapshot, no plain key in the snapshot, TOTP sign-in, backup again) |
| `make test-backup` | 27 passed (real restic, Postgres 16, local S3 over HTTPS) |
| `make e2e-export-import` | 1 passed (Local A -> Cloud fake VPS -> Local B) |
| statistics: payload snapshot + nothing before the wizard choice | `packages/server/tests/telemetry`, `packages/telemetry-relay`, wizard schema: 25 passed |
| `make fakevps-e2e` | 15 passed (no regression) |
| gitleaks v8.30.1 `git` over full history | no leaks, 44 commits (after commit 379d6bf) |

One test-only fix on the way: the restore e2e created a draft right after the connector
install returned `ready`, racing the hub's catalog sync of the fresh runner (IndexError on
an empty catalog lookup); the helper now waits up to 60 s for the entry.

## Open (owner-blocked or later)
- B8: the real minisign key (hardware-backed, offline), GHCR publishing, the release feed
  URL and `selfmcp-updater init` at install time; telemetry relay/collector hosting and
  endpoint (ADR 0002 Q4). `release.yml` has never run (B1).
- Panel toggle for statistics (WS-Panel), `zero_result_searches` not recorded by search,
  pre-update dump retention (ADR 0081 #6), "frozen" Inbox notice, the app image does not
  ship `/app/release-digests.json` yet (ADR 0058).
