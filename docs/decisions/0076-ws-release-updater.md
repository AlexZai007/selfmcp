# 0076 — M6 release pipeline and the updater

Date: 2026-12-04. Status: accepted (done locally). Implements PLAN M6 WS-Release+Updater
on the contracts of ADR 0074 (#1–#3). Touches ARCH §14.1. Reads ADR 0002 (Q6), 0068,
0070, 0072, 0074.

## Context
ADR 0074 fixed `release.json`, the decision function, the phases and the ports. This ADR
records how they run on a server: who writes the maintenance flag, who stops runners,
how the health gate proves clients stay logged in, and what the release step does without
the real key (B8).

## Decisions
1. **Updater container** (`deploy/images/updater.Dockerfile`, overlay
   `deploy/compose.updater.yaml`): Python + Docker CLI + Compose plugin, docker.sock, the
   stack folder mounted at the same path as on the host, state on its own volume
   (`updater/state.json`, file lock per run). Root with `CHOWN, DAC_OVERRIDE, FOWNER` only,
   so it can read and rewrite the installer's 0600 `.env` and keep its owner. Image pins
   are `.env` variables; the orchestrator gets its own (`SELFMCP_ORCHESTRATOR_IMAGE`,
   defaulting to the app image).
2. **Maintenance through `psql`** in the postgres container (the `settings` row
   `maintenance`), so it works when the app is broken. The app reads it with a 2 s cache
   (`ops.update.MaintenanceGuard`); `mcp_front` answers every tool call with the retryable
   `maintenance_tool_error` while it is on; listing tools keeps working.
3. **Runners stopped through the orchestrator API** (`selfmcp ops runners stop`, in the
   app container) so its backoff does not restart them; service instances are started
   again (`runners resume`) after `up` and after a rollback, before the health gate.
4. **Health gate grants made by the old version**: before maintenance the running app
   issues a read-only 1-day static token and, when an owner exists, a DCR client + code →
   OAuth refresh token (`ops health-prepare`). The new version must accept both
   (`ops health`: healthz, discover, tools/list with the static token, one refresh then
   tools/list with the new access token, every service instance running). The rotated
   refresh token is kept for a rollback's second gate; both grants are revoked afterwards.
   A failed `prepare` changes nothing.
5. **Failures.** Any step error rolls back (previous digests, no DB restore unless the
   migration itself failed). An expand-only violation in the new image also marks the
   release bad. A failed rollback leaves maintenance on and the run in the state file;
   the owner runs `selfmcp-updater resume`. Each finished run is a `update_run` row
   (`ops record-update`, scrubbed).
6. **No self-update.** `up` never includes the updater service; `selfmcp-updater
   self-update` pins the installed release's updater image and the owner runs
   `docker compose up -d updater`.
7. **Panel Updates screen** (`/panel/updates`): installed version, waiting release with
   reason and changelog (as data), last refusal, history; check, update now, hold. "Update
   now" needs a session + CSRF only: no approval action fits yet (open, needs a contract).
8. **Release step** (`tools/release.py`): `build` refuses tags, missing components, a
   validity over 30 days and non-expand-only migrations, using the updater's own parser;
   `sign` is a test signer (throwaway Ed25519 seed, minisign `ED` format, checked against
   the real `minisign -V` both ways); the real key signs offline. `.github/workflows/
   release.yml` (written, never run, off until `SELFMCP_RELEASE_ENABLED`): multi-arch
   images to GHCR, SLSA provenance per image (`attest-build-provenance`), third-party
   images copied to GHCR by digest (`mirror-plan` + `crane copy`), unsigned `release.json`.
9. **`make e2e-update`**: its own fake VPS (`selfmcp-e2eupdate`), images by digest from a
   registry on the bed's loopback, a file feed, releases signed with a key made at run time.

## Open
- Pre-update dumps on the updater volume are never pruned (data is never deleted); a
  retention rule needs the owner's choice.
- No Inbox topic for "update failed / rolled back" yet (contract change); the panel shows it.
- The installer must ship `compose.updater.yaml`, list it in `COMPOSE_FILE`, and write
  `SELFMCP_UPDATER_TOKEN`, `SELFMCP_UPDATER_IMAGE`, `SELFMCP_UPDATER_FEED` and run
  `selfmcp-updater init` with the release it installed.
