# 0073 — M5 close: setup closed for other owners, vaultd in Local mode, idempotent call log

Date: 2026-12-04. Status: accepted. Closes the M5 final review of
[ADR 0068](0068-m5-finish-integration.md) (commits ffc10ad, e4f98d7). Amends
[ADR 0072](0072-setup-api-review-fixes.md) #1, [ADR 0070](0070-ws-dbrole-packaging.md)
(app role) and [ADR 0067](0067-m5-integration.md) (`e2e-install-local`). Touches ARCH
§1.3 (via §6.4), §6.4, §12.1, §13.10 and the DB row of §2.

## Context
The M5 final review found two major and two minor issues, and one bug was still open:

- ADR 0072 #1 says an owner made another way counts as having its authenticator done,
  but the setup closed only when statistics and backup were also stored. On a server
  whose owner came from `selfmcp admin` (or from before M5) those two are never stored by
  this API, so the owner setup stayed open forever: any freshly issued setup token could
  pick the statistics choice and a backup target (an attacker's S3) and receive the new
  restic password.
- Local mode ran without vaultd, so the real `/setup/api/owner` answered 503 and
  `make e2e-install-local` ran phases 5-13 against the in-memory installer API.
- PLAN Status rows of WS-Provision, WS-Flow, WS-Migrate and WS-SetupAPI still listed
  items closed later by ADR 0067-0072 and carried two different test counts.
- `ensure_app_role` left the database's default `TEMPORARY` privilege of PUBLIC in place.
- The call-log writer re-queues a batch on any exception, also one raised after Postgres
  committed it (a lost commit reply, a cancel on the way out); `tool_call` had no key to
  recognise the second copy, so the log could hold a call twice (seen once under load).

## Decisions
1. **An owner this API did not make closes the owner setup from the start.** The setup is
   open only while `owner_via_setup` is set in the setup state; with an owner and without
   that flag, `owner`, `passkey-link`, `totp`, `totp/confirm`, `statistics` and `backup`
   answer 409 to every token. `status` and the password-checked calls are unchanged. The
   installer then stops with the server's plain reason ("change these settings in your
   panel"); installing onto a server set up another way stays unsupported, as before.
2. **Local mode runs vaultd.** The installer's Local stack adds the same overlays as Cloud
   (`compose.vaultd.yaml` + `compose.peers.yaml`, from the wheel's bundle or the
   checkout's `packages/vaultd`) to the `local` profile. `local.env` gains the vaultd
   image, a vaultd role password (generated once, kept) and, once switched, vaultd's own
   database URL. After `/healthz`, `LocalStack.ensure_vault_role` does what the Cloud step
   `vault_db_role` does: if the `vault_*` tables are not owned by `selfmcp_vault`, it
   writes the URL, runs `selfmcp-vaultd db-role` in a one-off vaultd container (the
   owner's URL goes in on stdin, never as an argument), then `up -d --wait vaultd`; a
   re-run changes nothing. The image comes from `--vaultd-image` (new option of `start`
   and `resume`, kept in `local.env`) until a release pins `RELEASE_VAULTD_IMAGE`;
   without one the phase is NEEDS_USER, never a dev tag. Nothing here is Linux-host
   specific: the socket is a named volume inside Docker's Linux VM (Docker Desktop on
   macOS, WSL 2 on Windows), where `SO_PEERCRED` and the peer uids work as on a VPS.
   `make local-up` (developer stack, no vaultd image given) is unchanged.
   `make e2e-install-local` builds both images and runs the whole install through the
   daemon against the real `/setup/api` of that stack: owner and vault through vaultd,
   setup token from the app container, sign-in with password + TOTP, device and one
   static token per client issued by the server, a real MCP `status` call with the
   token read from each rewritten client config. Each run uses its own compose project
   (a vault is created once per server and volumes are never removed by tests); its
   containers and network are removed at the end, volumes kept.
3. **PLAN Status rows** of WS-Provision, WS-Flow, WS-Migrate and WS-SetupAPI are marked
   closed, each item pointing at the ADR that closed it; one current test count each.
4. **No temporary objects for the app.** `ensure_app_role` revokes `TEMPORARY` on the
   database from PUBLIC and from the app role (the app never creates temporary objects;
   `pg_temp` is a place to shadow names and stage data unseen). The owner keeps it.
5. **Idempotent call-log writes.** Migration `0009_m5_tool_call_write_key` (expand-only)
   adds a nullable `tool_call.write_key uuid` and a unique index on `(ts, write_key)` (a
   unique index on a partitioned table must hold the partition key; partitions made later
   inherit it). `record()` gives each row a random key once; the key stays with the row
   while it waits and across re-queues; the insert is `ON CONFLICT (ts, write_key) DO
   NOTHING`. Rows written before 0009 have NULL keys and stay as they are (NULLs never
   conflict; nothing is deleted).

## Why
1 makes ADR 0072's claim "a leaked setup token is worthless once the owner setup is done"
true for every server, not only for those set up through the installer. 2 removes the
last M5 path where the installer talked to a stand-in instead of the server, and puts the
vault in Local mode behind the same boundary as Cloud. 5 fixes the cause (no way to tell
a committed row from a new one) instead of guessing at which exceptions follow a commit.

## Tests
`packages/server/tests/setup_api`: an owner made by the CLI → `statistics`, `backup`
(S3 and none) and `passkey-link` answer 409 for two freshly issued tokens and nothing is
stored (fails without the fix). `packages/core/tests/test_app_role.py`: no TEMPORARY for
the role or in PUBLIC's ACL entry; `CREATE TEMP TABLE` refused. `packages/server/tests/
calllog/test_calllog_db.py`: a batch committed and then failed is re-queued and written
once (three rows, three keys). `packages/installer/tests/localmode`: overlays on the
compose command line, vault role step once with the owner URL only on stdin, kept env,
NEEDS_USER without a vaultd image; `test_config_render.py`: vault keys opt-in and kept.
`make e2e-install-local`: the whole install against the real server, vault tables owned
by `selfmcp_vault`, vaultd logs `exclusive: True`.

## Results on the final tree (2026-12-04)

| Command | Result |
|---|---|
| `make ci-local` | lint, mypy (433 files), licences, static, db check, unit native 3834 passed / 9 skipped, unit Linux 3813 / 30 skipped, integration 120 passed / 1 skipped, tg 81 passed: green; Windows not run (B1/B7) |
| `uv run pytest packages/installer packages/device-helper -q` | 804 passed, 4 skipped |
| `packages/server/tests/setup_api` | 21 passed |
| `make e2e-install FIXTURE=macos` (own bed `selfmcp-e2einstall-m5close`, net 10.236.0, own image tags) | flow 144 passed / 2 skipped; fresh fake VPS 12 passed / 1 skipped (the Local test, run by its own target) |
| `make e2e-install-local` (Docker Desktop on macOS, project `selfmcp-e2elocal-<run id>`) | 1 passed: whole install against the real `/setup/api`, vaultd on its own role, `exclusive: True` |
| `make fakevps-e2e` (own bed `selfmcp-fakevps-m5close`, own ports and state) | 15 passed, 323 s: no regression |
| gitleaks v8.30.1 `git` over full history (after commit bf78a6f) | no leaks, 42 commits |

Met on the way, not in M5 code: `packages/core/tests/test_db_integration.py::
test_catalog_state_seeded_and_procrastinate_present` fails when run *after*
`packages/server/tests/calllog` against the same test database (a calllog test bumps
`catalog_state.version` through `PgTestCatalog`); `make ci-local` runs core first and is
green. Left as is (test-order dependency, existing before this change).
