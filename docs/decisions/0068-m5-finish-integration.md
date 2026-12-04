# 0068 — M5 finish integration: the real installer API wired, app DB role, link escapes

Date: 2026-12-04. Status: accepted (integrated locally). Integrates
[ADR 0069](0069-ws-installer-safety.md) (WS-InstallerSafety),
[ADR 0070](0070-ws-dbrole-packaging.md) (WS-DBRole + Packaging),
[ADR 0071](0071-ws-setup-api.md) / [ADR 0072](0072-setup-api-review-fixes.md)
(WS-SetupAPI and its review fixes), and closes the "Not done" list of
[ADR 0067](0067-m5-integration.md) except the items below. Touches ARCH §1.1, §6.4,
§13.1, §13.4.

## Context
The three last M5 workstreams were built and reviewed apart on one tree. Their numbers
collided while they ran: each picked a free number, and the files ended up as 0069
(InstallerSafety), 0070 (DBRole), 0071 + 0072 (SetupAPI), with 0068 unused but quoted in
the workstreams' notes as "taken". The DBRole review left seven minor findings open
("nothing serious"); the other two workstreams fixed theirs.

## Decisions
1. **Numbering.** The workstream ADRs keep 0069-0072 (every in-code reference already
   matches them); this integration takes the free 0068. The "numbered because" notes in
   0069 and 0071 are removed, and all four now say they are integrated here.
2. **Shared changes accepted as built.** `setup_api` in `DEFAULT_MODULES` before
   `mcp_front`; `selfmcp admin setup-token`; notes owner import; `HubApi.put_secret(kind)`;
   `upload.runtime` builds `HttpInstallerApi` + `WizardSignIn` when `ctx.api` is unset
   (the `FakeInstallerHub` stays a test seam only); the daemon signs out at DONE;
   `paths.content` as the one "inside" check for scanner, groups and mover;
   `ClientRewrite.config_paths`; the `migrate` one-shot service and `selfmcp_app` role;
   the wheel's package data; `e2e-install` runs the whole install against the real
   `/setup/api` routes (in-process and over HTTPS on a fresh fake VPS).
3. **DBRole review minors fixed here.**
   - vaultd's `access_report` is never `exclusive` when vaultd itself is connected as a
     named administrator or any superuser (`own_role: false`). Before, the overlay's
     fallback URL (the owner, until the installer's vault role step runs) made the new
     admin exemption report `exclusive: True` for a superuser connection.
   - `ensure_app_role` grants sequences one by one and never one named `vault_*` or owned
     by a `vault_*` table (a later identity column stays vaultd's).
   - The app role's password goes to Postgres as a SCRAM-SHA-256 verifier built on the
     client (`PGconn.encrypt_password`), so a logged `ALTER ROLE` holds nothing that
     signs in.
   - `tools/dist_check.py` fails when the installer wheel ships a file under
     `catalog/connectors` or `deploy/host` that git does not track.
   - Left open, recorded in PLAN: pin every action in `publish.yml` by commit SHA before
     B8 turns it on; audit tables (`auth_event`, `connector_audit`) append-only for the
     app role and a date window on `selfmcp_ensure_tool_call_partition` (hardening, not
     a spec requirement).
4. **The `selfmcp-e2elocal` project volume is left alone.** It holds a Postgres cluster
   whose passwords nobody has any more (ADR 0070 "found on the way"); the integration ran
   `make e2e-install-local` under its own project. Installer and test code never remove
   volumes; the owner may remove that one by hand.

## Why
- One number per decision and references that resolve are what make `docs/decisions/`
  usable; renumbering four files and ~60 references for a gap is churn with no reader
  benefit.
- The vaultd exclusivity line is a security signal read by people and tests; it must not
  go green for the one configuration (owner connection) it exists to catch.

## Not done (owner-blocked unless said otherwise)
- B1/B7: Windows-native unit runs, the nightly `windows-native-e2e`, the manual gate.
- B8: PyPI name and first publish, published images and GHCR digests, signed releases.
- Not owner-blocked, open: Local mode has no vaultd, so the real `/setup/api` owner
  creation answers 503 there and `e2e-install-local` still runs phases 5-13 against the
  in-memory API; server calls that answer 409 until built (vaultd recovery-phrase rotate,
  a passkey registration page for the installer, sign-in with a TOTP recovery code,
  where `catalog_id` for drafts comes from); `rollback-clients` re-pulling moved values
  needs the CLI sign-in; real OCR never run; image digests not identical across builds.
  The call-log writer can write a batch twice after a late exception (see Results).

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/installer packages/device-helper -q` | 801 passed, 4 skipped (real OCR ×2, Windows-only trash ×2) |
| `packages/core` + `packages/vaultd` with the test DB (incl. the new role tests) | 811 passed, 1 skipped (live Telegram, B5) |
| `make e2e-install FIXTURE=macos` (own bed `selfmcp-e2einstall-m5fin`, net 10.233.0, own image tags) | flow 144 passed / 2 skipped (in-process real `/setup/api` included); fresh fake VPS 12 passed / 1 skipped (the Local test): provisioning, then phases 5-13 over HTTPS, real MCP `status` from Claude Code, Codex, Cursor; vaultd `exclusive: True, own_role: True`; 407 s |
| `make e2e-install FIXTURE=windows` (same bed, re-created fresh) | flow 144 passed / 2 skipped; fresh fake VPS 12 passed / 1 skipped; 394 s |
| `make e2e-install-local` (project `selfmcp-e2elocal-m5fin`) | 1 passed (real Docker; phases 5-13 still on the in-memory API, see Not done) |
| `make fakevps-e2e` (second bed `selfmcp-fakevps-m5fin`, own ports and state, fresh volumes) | 15 passed, 329 s: no regression |
| `make dist-check` | wheels byte-identical over two builds; no untracked file in the wheel; package data found from the install |
| `make ci-local` | lint, mypy (438 files), licences, static, db check, unit native 3828 passed / 9 skipped, unit Linux 3807 / 30 skipped, tg 81 passed: green; integration 120 passed / 1 skipped on its own re-run (see below); Windows not run (B1/B7) |
| gitleaks v8.30.1 `git` over full history (after commit ffc10ad) | no leaks, 40 commits |

Flakes met on the way (none in M5 code):
- `orchestrator/tests/test_engine.py::test_host_firewall_ack_gates_start_and_covers_installs`
  (unit Linux): the test's stand-in host unit could write an `.applied` marker after the
  orchestrator had removed the rules file. Fixed in the test (a marker written for a
  removed rules file is dropped, as the real unit applies atomically).
- One `unit-native` run hung at ~75 % near `gateway/test_remote.py` while two fake-VPS beds
  were up; killed after 30 min, the gateway tests pass alone (261 in 10 s) and the next
  full run was green. Not reproduced.
- `integration/front/test_front_m1.py::test_front_on_real_catalog_tiering_and_gateway` once
  saw every call-log row twice under load (passes 5/5 alone and in the integration re-run).
  `calllog.writer.flush` re-queues a batch on any exception, including one raised after the
  commit, so a write can repeat; `tool_call` has no idempotency key. Open (PLAN).
- Integration once failed with "no non-overlapping IPv4 address pool": too many
  leftover compose networks of stopped test beds on this Docker. Freed by removing this
  integration's own beds (`compose down` without `-v`; volumes kept).
