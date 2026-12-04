# 0067 — M5 integration: every installer phase in the daemon, server API still missing

Date: 2026-12-04. Status: accepted (integrated locally; M5 **not** closed). Closes the
"shared changes" lists of [ADR 0062](0062-ws-scan-filter.md),
[0063](0063-ws-flow-wizard.md), [0064](0064-ws-provision-hardened.md),
[0065](0065-ws-migrate-trash-device.md) / [0066](0066-ws-migrate-review-fixes.md) as far
as listed below. Touches ARCH §5.5, §13.3 (rows 8, 9, 12), §13.7, §13.8.

## Context
The M5 workstreams (Flow + Wizard, Provision, Scan + Filter, Migrate + Trash + device)
were built and reviewed apart on one tree. Each phase existed as a class, but the daemon
collected only provisioning and the wizard's own phases: scan, filter, upload, verify,
clients, cleanup and connectors were never composed, phases 8 (notes upload), 9 and 12
had no owner, and nothing gave the migration an owner session. The server side these
phases call (`/setup/api/*`, device and token issuing for the installer, vault put/read,
drafts with `secret_refs`, content upload, manifest, backup status) does not exist.
The ADR numbers 0062-0066 are unique (the 0063 collision was resolved by the workstreams).

## Decisions
1. **Phase composition.** `daemon.PHASE_PROVIDERS` = provision, scan, filter, upload,
   clients, trash; each has `phase_set.phases(ctx)`. New package `installer/upload/`
   (integration-owned): `UploadPhase` (8), `VerifyPhase` (9), `ConnectorsPhase` (12).
   `upload.runtime.Runtime` caches, per daemon run, the scan, the migration plan, the
   ledger and the owner session, and carries the test seams from `ctx.extra`.
2. **One installer API.** `upload.api.InstallerApi` = `device.hub.HubApi` + `ContentApi`
   (`put_file` → server SHA-256, `put_document`, `manifest`, `backup_status`).
   `FlowContext` gains `api` and `owner_session`. Both are unset in a real run until the
   server routes exist: phase 8 then fails with one plain line ("this SelfMCP server
   does not offer the installer API yet …") instead of pretending. The wizard's owner
   phase does not yet produce an `OwnerSession` (it needs a server sign-in call).
3. **Upload order (phase 8).** Moved values and document images → vault (resumable by the
   ledger fingerprints, ADR 0066 #1), redaction map → vault, then redacted files only
   through the `RedactionBundle` gate (never-read or changed files are refused, listed as
   "not uploaded"); a reviewed file that changed re-runs the review once inside the phase;
   then `migrate_and_register` (MCP secrets → vault, drafts, device). Uploaded kinds:
   vault notes and images, CLAUDE.md, skills, agents, commands, memory, Codex AGENTS.md;
   never client configs, `client_env`, project `.mcp.json`, hard excludes, placeholders.
   Every file is recorded in `~/.selfmcp/upload-manifest.jsonl` (`UploadedFile`).
4. **Shared fixes.** `run_phases` marks a mode-skipped phase (`ssh` in Local mode)
   `skipped` when no phase object exists (Flow #3). `secret_value_reason` drops
   sentence-end punctuation after a URL before parsing (`http://127.0.0.1:8765.` was a
   "credential in URL", Flow #2); `api_hash` names are secret names (ADR 0066 "found").
   `packages/device-helper` is a workspace member (root `pyproject.toml`, `uv.lock`,
   mypy path; installer depends on it); `psutil`/`send2trash` are mypy
   `ignore_missing_imports` (the local ignores and the `importlib` workaround are gone).
   Local mode takes `ctx.extra["compose_project"]` so an e2e never touches project
   `selfmcp`.
5. **Fakes in the package.** `FakeHub` moved from the tests to
   `selfmcp_installer.testing.hub`, typed, plus `FakeInstallerHub` (content API, a
   verified-backup switch, corrupt server copies). `tests/wsmigrate_fakes.py` re-exports.
6. **Acceptance targets** (`mk/install.mk`, CI job `e2e-install`, never run on GitHub,
   B1): `make e2e-install FIXTURE=macos|windows` = `e2e-install-flow` (the whole daemon
   flow on that synthetic home in a `python:3.12-bookworm` container,
   `tests/flow/test_whole_install.py` + the filter gate and fixture tests) +
   `e2e-install-provision` (fresh fake VPS, ADR 0064). `make e2e-install-local` = real
   Docker preflight + compose `local` profile under project `selfmcp-e2elocal`, then
   phases 5-13 on the macOS home; containers stopped, volumes kept.
7. **What the whole-flow test proves** (both homes; with and without a verified backup):
   DONE through the daemon; drafts and offered connectors equal `expected.yaml`; one
   device with the expected facts; every token and every verifying computer connection
   bound to it; each `detect` value in the vault and in no uploaded file; excluded files
   never read or uploaded; project `.mcp.json` byte-identical; local-only entries kept;
   every rewritten client verified; cleanup disabled (nothing moved) without a verified
   backup, and only confirmed content files moved with one; recovery kit offered; no
   planted value in the state or the new log lines.

## Not done (PLAN M5 Status)
- **WS-SetupAPI (server):** `/setup/api/*` incl. the kit refill calls and RP ID
  `localhost` (ADR 0063), `selfmcp admin setup-token`, an owner sign-in that yields the
  installer's `OwnerSession`, the `InstallerApi` routes and their HTTP client. Until then
  every check above runs against `FakeInstallerHub`, and a real install stops at phase 8.
- The app still connects as the Postgres superuser (vaultd `exclusive: False`, ADR 0064).
- No published app image; the wheel ships neither the curated catalog nor first-party
  manifests (`upload.runtime.default_catalog` finds them only in a source checkout), nor
  the vaultd compose files.
- `rollback-clients` restores vault-moved values only once the CLI can sign in (ADR 0063).
- `ClientRewrite.config_path` holds one path (Windows Claude Desktop has two).
- Real OCR never run; HEIC without the extra goes to review.
- Windows-native runs, the nightly `windows-native-e2e` and the manual gate (B1/B7).

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/installer packages/device-helper -q` | 715 passed, 4 skipped (real OCR ×2, Windows-only trash ×2) |
| `make e2e-install-flow FIXTURE=macos` / `FIXTURE=windows` (python:3.12-bookworm container) | 96 passed, 2 skipped each (whole flow ×2 backup variants, file-changed review, no-API stop, filter gate, fixtures) |
| `make e2e-install-provision` (fresh fake VPS) | 9 passed, 1 strict xfail (vault tables, ADR 0064), 200 s |
| `make e2e-install-local` | 1 passed (real Docker, project `selfmcp-e2elocal`; containers stopped, volumes kept) |
| `make ci-local` | all run steps green: lint, mypy 422 files, licences, static, db check, unit native 3717 passed / 9 skipped, unit Linux 3696 / 30 skipped, integration 120 passed / 1 skipped, tg 81 passed; Windows not run (B1/B7) |
| `make fakevps-e2e` (second bed `selfmcp-fakevps-m5int`, own ports, no `down`) | 15 passed, 324 s: no regression |
| gitleaks v8.30.1 `git` over full history (after the commit) | no leaks |
| Windows-native, nightly `windows-native-e2e`, manual gate | not run (B1/B7, owner-blocked) |

Note: the `make e2e-install` flow half runs against `FakeInstallerHub`, not a server: it
proves the installer side of every acceptance item, not the server routes.
