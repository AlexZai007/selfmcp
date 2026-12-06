# 0071 — WS-SetupAPI: the installer API on the server, owner sign-in, real HTTP client

Date: 2026-12-04. Status: accepted; integrated by [ADR 0068](0068-m5-finish-integration.md); amended by
[ADR 0072](0072-setup-api-review-fixes.md) (single-use setup, per-act approval). Closes the first
"blocks M5" item of [ADR 0067](0067-m5-integration.md): `/setup/api/*`,
`selfmcp admin setup-token`, the owner sign-in that yields the installer's
`OwnerSession`, the `InstallerApi` routes and an HTTP client replacing `FakeInstallerHub`.
Touches ARCH §13.3, adds §13.10. Reads ADR 0004, 0020, 0049, 0064, 0067.

## Context
Every installer phase after 7 talked to an in-memory hub. A real install stopped at phase
8 with "no installer API". ADR 0004 #3 requires that only the owner, freshly signed in,
can register a computer and get tokens bound to it; the installer must not be able to
grant that to itself.

## Decisions
1. **Setup token.** `selfmcp admin setup-token` (run over SSH by the provisioner) prints a
   one-time bearer `smcp_setup_…`; only its SHA-256 is kept (`<secrets>/setup-token.json`,
   0600), it lives 2 h, a new one replaces the old one. It authorises the owner-setup
   routes of phase 5 only (`HttpOwnerSetup`, unchanged wire format), never device or
   token routes.
2. **Owner sign-in = password + a fresh authenticator code** (`POST /setup/api/session`).
   The code goes through the auth module's TOTP check with its replay guard, so a code
   works once; the lockout and rate limits of `/login` apply. The answer is an installer
   session `smcp_inst_…`, held as a hash in memory only (8 h, at most 16; a server
   restart signs the installer out). Sign-in unlocks the vault with the same password
   (or the separate vault password the form then asks for). Passkey sign-in in the
   local wizard is not built: the passkey ceremony belongs to the server's origin.
3. **Owner approval enforced by the server.** Registering a device, issuing a token and
   reading a file-store secret need a sign-in younger than 1 h, else 401 with
   `reauth: true`; the client then asks the wizard once and retries. Tokens are issued
   only for devices this installer registered (`state.json` keeps their ids): `helper`
   = exactly `device:facts`, `verify` = read-only, 1 day, `local_client` = the full
   preset with the client's family; all bound to the device (ADR 0020 family names).
4. **Secrets.** `kind=personal` → vaultd `add_item` (a personal item; reading it back is
   refused: "shown only in the panel"); `kind=connector` → the connectors module's
   owner service item, so a reviewed draft can bind it while the vault is locked.
   Drafts are built in the owner channel and may name only connector items this
   installer created; a manifest with a secret-shaped value is refused. Backup
   credentials and the restic password are sealed with the server key.
5. **Content.** `PUT /files?path=` places `vaults/<v>/…` in the notes repo, `…/skills/
   <name>/…` in the skills root, the rest under notes `imported/`; leading dots are
   stripped; one git commit per file (`NotesService.import_file`, undone on a git error).
   `GET /manifest` re-reads and re-hashes what is stored. `GET /backup/status` reports the
   chosen target with `verified_at = null` until restic lands (M6), so the cleanup gates
   stay closed.
6. **Bookkeeping, not a migration.** `<data>/setup/state.json` holds refs, paths, choices
   and device ids (never values); no new table.
7. **Client.** `upload.http.HttpInstallerApi` implements `InstallerApi`;
   `upload.runtime` builds it from the canonical URL when `FlowContext.api` is unset, with
   `upload.signin.WizardSignIn` (form `upload.signin`, 5 tries) as the session source and
   the re-sign-in hook. `ctx.extra["http_client"]` is the test seam (ASGI, TLS + address
   map). HTTPS is required except for localhost.
8. **Not wired yet (409 with a plain reason):** passkey links (server registration page),
   recovery-phrase rotation (vaultd has no rotate call), TOTP recovery-code sign-in.
   *Update:* passkey links and rotation are built in ADR 0108.
   Without vaultd owner creation answers 503 (Local mode needs vaultd, ADR 0070).

## Why
The server decides, so a compromised or buggy installer cannot get a device or token
the owner did not approve with a fresh code (as first built, one code approved anything
for 1 h; ADR 0072 #3 limits each code to one act of each kind); memory-only sessions keep nothing to steal on
disk; a JSON bookkeeping file avoids a schema change for data the installer alone uses.

## Tests
`packages/server/tests/setup_api` (routes, approval expiry, refusals, client wire format,
12 tests); `packages/installer/tests/flow/test_whole_install_server.py` (whole daemon flow
against the in-process app, both homes); `tests/e2e/install/test_install_real_server.py`
(fresh fake VPS, HTTPS, Postgres + vaultd, real MCP `status` calls).
