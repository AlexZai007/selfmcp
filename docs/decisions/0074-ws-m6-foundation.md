# 0074 — M6 foundation: release, updater, backup, export and statistics contracts, migration 0010, expand-only check, dependency lock

Date: 2026-12-04. Status: accepted (done locally). Implements the foundation of PLAN M6
(updates, backups, export/import, statistics). Touches ARCH §2, §12.2, §14.1–14.3, §16.
Reads ADR 0002 (Q4, Q6), 0041 #3, 0050, 0061, 0068, 0071, 0072, 0073.

## Context
M6 is built by parallel workstreams (Release, Updater, Backup, Export, Stats, Panel; PLAN
M6 "Boundaries"). Only this workstream edits the shared contracts, migrations, the
workspace `pyproject.toml`/`uv.lock` and the markers, so the seams, fakes, tables and
dependencies land first. Owner-blocked: the real signing key, GHCR and PyPI (B8), and a
hosted relay/collector (ADR 0002 Q4). Nothing here signs a real release, runs restic,
moves data or sends statistics.

## Decisions
1. **`release.json`** (`contracts.releases`): schema `selfmcp.release/v1`; `version`,
   monotonic `seq` (all channels), `channel` (`stable`/`alpha`), `published_at`,
   `expires_at` (≤ 30 days after publication; the project re-signs), `migration_head`,
   `min_from` (the oldest *installed seq* that may move directly; a seq, not a version, so
   no version arithmetic), `images` (component → `repo@sha256:<64 hex>`, tags refused;
   `app`, `vaultd`, `orchestrator`, `updater` required), `digests` (the `ReleaseDigests`
   tables), `changelog` (≤ 4,000 chars), optional `next_key`. The parser refuses unknown
   keys. **The signature is minisign over the exact file bytes**: verify first, parse only
   verified bytes (`check_signed`), so no canonical JSON is needed. Only prehashed `ED`
   signatures; the trusted comment is covered by the global signature. Ed25519 is checked
   with libsodium (`selfmcp_updater.minisign`, pynacl, as vaultd); the contract parses the
   formats and builds the signed messages (stdlib). **Key rotation**: a release signed by
   the current key may carry `next_key`; `KeyRing.rotate` trusts it only after that
   release is applied. Tests sign with a throwaway Ed25519 key generated at test time
   (`selfmcp_updater.testing.new_test_key`); the real offline key is B8.
2. **What the updater does with a release** (`decide`), refusals first: `downgrade`
   (`seq ≤ installed`), `expired` (freeze attack or stale mirror; updates stay frozen),
   `too_old` (`installed seq < min_from`), `marked_bad` (failed its health gate here),
   `wrong_channel`; then waits: `held` (panel button), `lag` (stable: 72 h after
   publication), `window` (a random moment in server-local 03:00–05:00 picked once per
   release by `pick_apply_at` and stored). A manual "update now" passes `apply_at=now`
   and `held=False`; the lag still holds on stable.
3. **Updater state machine** (`contracts.updater`): phases `maintenance → snapshot →
   pull → migrate → up → health → finishing → done`; failure paths `restore_db` (only
   from `migrate`) and `rollback → rolled_back | failed`. `advance` is the only way a run
   moves and records where it failed. `rollback_plan`: redeploy the previous digests;
   restore the database **only** when the migration failed; recreate vaultd only when its
   digest changed and new containers had started; mark the release bad only when the
   release is at fault (`migrate`/`up`/`health`), not for a full disk or an unreachable
   registry (retried next day). The updater's state is a JSON file on its own volume
   (`selfmcp.updater-state/v1`), not a table, so a `pg_restore` cannot erase the record
   of the run that caused it; `update_run` is the panel's copy. Maintenance mode is the
   `settings` row `maintenance`; the MCP front answers every tool call with
   `maintenance_tool_error` (retryable, 120 s). The health gate needs all of `healthz`,
   `discover`, `tools_list`, `oauth_refresh`, `service_connectors` within 120 s.
   **Expand-only check**: `selfmcp_core.db.expand_only` reads revision sources with
   `ast` and refuses drops, renames, narrowing `alter_column`, `DELETE`/`TRUNCATE`/`DROP`/
   `RENAME`/`SET NOT NULL`/`TYPE` in SQL, dynamic SQL and unique indexes unless the line
   carries `# expand-only: reviewed`, and a `downgrade()` that does not raise. Revisions
   0001–0009 are grandfathered (closed list); `tests/static` checks the rest;
   `selfmcp db expand-check --from <head>` is what the updater runs in the new image.
4. **Backups** (`contracts.backups`): targets and field names equal the setup API's form
   (a test pins it); `repository()` builds the restic string, credentials go to restic
   only as environment variables. Sources: full `pg_dump` (vault tables included), notes
   repo, skills, profile, files (opt-in), vault blobs, config, connector sources and
   `backup: true` volumes, the outbox send ledger (ADR 0041 #3), and
   `secrets/server.key.wrapped`. **Deviation from S24's wording**: the server key is
   wrapped by the vault key VK, not by RK: the server holds the recovery phrase only during
   setup, and VK is reachable from both the password and the phrase. vaultd gains
   `wrap_server_key`/`unwrap_server_key` (app role, needs unlocked) in WS-Backup, which
   adds them to the RPC table, client, fake and daemon in one change. Retention 7/4/6,
   weekly `check --read-data-subset=5%`, nightly 02:30; "no backups" keeps cleanup off
   (`cleanup_allowed`, O27). `RESTORE_ORDER` is shared by restore and import: fetch,
   verify, stop, files, database, migrate, vault unlock, server key, hostname,
   connectors (from pinned artifacts), up, health.
5. **Export archive** (`contracts.bundle`): `MAGIC | u32 header_len | header JSON |
   frames`; frames are AES-256-GCM over 1 MiB chunks of a gzip'd tar, nonce = 8-byte
   prefix + frame index, AAD = header SHA-256 + index + "last" flag (no reorder, drop or
   truncation). A random data key is wrapped per **key slot**: `recovery` (HKDF-SHA256 of
   the 24-word phrase's entropy; required) and optionally `password` (Argon2id with the
   vault's parameters), because ARCH §14.3 lets import ask for either. The header is
   canonical JSON and holds nothing secret. Members: relative POSIX names, regular files
   and folders only, extracted with the `data` filter. `manifest.json` lists every member
   with its SHA-256 and the table list. **Table policy** classifies every table:
   `export` (incl. `owner`, `passkey`, **`device`, `device_fact`**, connectors, catalog,
   outbox, vault tables, logs, the three new tables), `rebuild` (`note_chunk`, registry
   snapshot), `transient` (`job`, `inbox_item`, `connector_event`, `scaffold_test_run`),
   `never` (**`token`**, `auth_code`, `client_connection`, `oauth_client`,
   `panel_session`, `approval`, `upstream_oauth_state`, `push_subscription`,
   `connection_network`): every AI client signs in again on the new server. A table
   without a policy stops the export (`unclassified`; unit test over the models,
   integration test over the real database). Data dumped at head X loads only into
   head ≥ X (`can_import`). A backup, unlike an export, is a full dump (same server).
6. **Statistics payload** (`contracts.stats`): exactly the ten fields the wizard discloses
   (`PAYLOAD_FIELDS`, pinned by a test), each a closed set or a bucket (`0`, `1-10`,
   `11-100`, `100+`; RAM `<2G`, `2-4G`, `4-8G`, `8G+`); unknown modules, error kinds and
   catalog ids outside the published allow-list are dropped by `build_payload` and refused
   by `parse_relay_body`. `daily_id` is 128 random bits per UTC day, nothing else
   identifies the install. `stats_enabled` is true only after the wizard said yes, without
   `SELFMCP_TELEMETRY=0` and with an endpoint configured (none yet, ADR 0002 Q4). The relay
   forwards only `content-type`. The exact sent bytes are stored per day in `stats_report`.
7. **Migration `0010_m6_ops_history`** (expand-only): tables `update_run`, `backup_run`,
   `stats_report`. Nothing existing changes.
8. **Packages**: new workspace members `packages/updater` (`selfmcp-updater`: core,
   `pynacl`, `httpx`, `starlette`, `uvicorn`; restic and `pg_dump` are image binaries)
   and `packages/telemetry-relay` (`selfmcp-telemetry-relay`: core, `starlette`,
   `uvicorn`, `httpx`), each a README and a stub entry point. Locked once; no new
   third-party package entered the lock. **Not added:** a docker SDK (httpx over the
   socket, as the orchestrator), a restic or minisign Python wrapper, `zstandard`
   (gzip is enough), a TUF client (after alpha, S32).
9. **Marker `m6`**; `tests/integration -m m6` is in `make ci-local` and CI (exit 5
   tolerated in CI until an M6 integration test exists).

## What each workstream consumes
| Workstream | Uses |
|---|---|
| WS-Release (`tools/release*`, `.github/workflows/release.yml`, `deploy/release-keys/`) | `Release.to_bytes`, `parse_release`, `IMAGE_REF_RE`, `REQUIRED_IMAGES`, `MAX_VALIDITY`, `selfmcp_updater.minisign.sign`/`public_key_of`, `expand_only.check_after` as a release gate, `ReleaseDigests` |
| WS-Updater (`packages/updater/**`, updater image, `make e2e-update`) | `check_signed`, `KeyRing`, `decide`, `pick_apply_at`, `UpdateRun`/`advance`/`rollback_plan`, `UpdaterState`, `Maintenance`, `HEALTH_CHECKS`/`HealthReport`, ports `ReleaseFeed`/`StackControl`/`DbSnapshots`/`Migrator`/`HealthGate`/`UpdaterStore`, `Ed25519Verifier`, `new_test_key`, fakes; table `update_run` (`UpdateHistoryRow`); CLI `selfmcp db expand-check` |
| WS-Server-Maintenance (app side, in WS-Updater) | `MAINTENANCE_SETTING_KEY`, `Maintenance.from_json`, `maintenance_tool_error`, `STOP_DURING_UPDATE` |
| WS-Backup (restic jobs, `selfmcp-install restore`, `make e2e-restore`, vaultd wrap RPC) | `BackupTarget` (+ setup API state), `BACKUP_SOURCES`/`sources_for`, `NEVER_BACKED_UP`, `RETENTION`, `CHECK_SUBSET`, `snapshot_tags`, `BackupRepo`/`PgDumper`, `RESTORE_ORDER`/`check_restore_order`, `cleanup_allowed`; table `backup_run`; fakes `FakeBackupRepo`, `FakePgDumper` |
| WS-Export (`selfmcp export`/`import`, `make e2e-export-import`) | `BundleHeader`/`parse_header`, `KeySlot`, `frame_nonce`/`frame_aad`, `recovery_kek`, `PASSWORD_KDF`, `ExportManifest`, `SECTION_PATHS`, `safe_member_name`/`check_member`, `TABLE_POLICY`/`EXPORT_TABLES`/`NEVER_EXPORTED`/`unclassified`, `SETTINGS_NOT_EXPORTED`, `can_import`, `RESTORE_ORDER` |
| WS-Stats (sender in the server, `packages/telemetry-relay`, `docs/TELEMETRY.md`) | `StatsInputs`/`build_payload`, `StatsPayload.to_bytes`, `DailyId`, `stats_enabled`, `parse_relay_body`, `RELAY_PATH`/`RELAY_MAX_BYTES`/`RELAY_FORWARD_HEADERS`; table `stats_report`; `FakeCollector` |
| WS-Panel (update/backup screens) | `UpdaterState` (via the updater API), `update_run`, `backup_run`, `stats_report` (last payload verbatim), `Wait`/`Reject` reasons for plain text |
| All | marker `m6`; `selfmcp_core.testing.m6_fakes`; only this workstream edits `contracts/`, migrations, `pyproject.toml`, `uv.lock` |

## Not done here
Every implementation: the updater driver and image, Docker and restic ports, the
release pipeline (SLSA, GHCR mirroring), the maintenance hook in the MCP front, backup
and check jobs, restore, export/import, the relay app and sender, `docs/TELEMETRY.md`,
panel screens, `make e2e-update`/`e2e-restore`/`e2e-export-import`. Owner-blocked: the
signing key, publishing and hosting (B8, ADR 0002 Q4/Q6).

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `make ci-local` | lint, mypy (445 files), licences, static (incl. expand-only), db check, unit native 3946 passed / 20 skipped, unit Linux 3936 / 30 skipped, integration 120 passed / 1 skipped, tg 81 passed: green; Windows not run (B1/B7) |
| `uv run pytest packages/core/tests/contracts -k m6 packages/updater packages/telemetry-relay` | M6 contracts, fakes (incl. a reference update/rollback walk), 0010 upgrade from 0009 + table policy over the real database, real Ed25519 with a key made at test time |
| gitleaks v8.30.1 `dir` over the new and changed folders | no leaks |

The first run failed `packages/core/tests/test_models.py` (expected table set and head
pinned to M5); updated to include the M6 tables and head `0010_m6_ops_history`.
