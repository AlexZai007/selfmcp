# 0040 — M3 foundation: approval, vaultd and scope contracts, migration 0005, dependency lock

Date: 2026-12-03. Status: accepted (done locally). Implements the "Interfaces" line of PLAN
M3 and the contract half of "Carried from M2b" (ADR 0039 #5). Touches ARCH §5.3, §6.4,
§7.1, §16. Reads ADR 0002 (Q1, Q2, Q5), 0020 (#15, #16, #19, #20, #24, #30), 0021.

## Context
Six M3 workstreams (vault, approvals, gateway/outbox, panel, upstream OAuth, eval) are built
in parallel. They need the seams, the fakes, the tables and the lock file first, and only
this workstream may edit contracts, migrations, `pyproject.toml` and `uv.lock`.

## Decisions
1. **Approval flow is three calls** (`contracts/approvals.py`): `challenge(action, target)`
   → `verify(challenge_id, PasskeyProof | TotpProof)` → `ApprovalToken` →
   `consume(token, action, target)` by the module that acts. `consume` is the addition to
   the PLAN sketch: without it a token is a bearer value any code path could replay.
   Challenge 5 min, token 60 s, both single use, five wrong proofs lock a challenge.
2. **The WebAuthn challenge is `challenge_digest(action, target, nonce)`** — SHA-256 over a
   domain tag and length-prefixed `action, id, field, draft_id, nonce` (ARCH §6.4's
   `H(action, item, field, draft_id, nonce)`). The app and vaultd compute it independently,
   so an assertion for one draft, item or connector cannot approve another. Actions are a
   closed list (`ApprovalAction`): drafts, connector install/update, egress widening,
   notify enabling, device registration, Inbox answers, vault reveal/TOTP, passkey add,
   connection widening, revoke-all, export, federation invite/approve.
3. **vaultd is the authority for `vault.reveal`, `vault.totp` and `passkey.add`.** For
   these the token keeps the raw proof (`verified_by="vaultd"`) and vaultd verifies it
   against the keys it pinned; a token without the proof is rejected. A compromised app
   therefore cannot approve a reveal or pin its own key. Other actions are verified by the
   app component, which may ask vaultd (`approval_verify`) so its keys are the pinned ones.
4. **The vaultd RPC schema is data** (`contracts/vault.py`: `RPC_METHODS` with roles, lock
   needs, parameters, required approval; `ERROR_CODES`; `VaultClient` protocol), rendered
   into `docs/schemas/vaultd-rpc.md`; a test keeps the two identical. The README of
   `packages/vaultd` stays within 30 lines and points there. JSON-RPC 2.0, one object per
   line. Error messages are the code only, so no exception text (and no secret) crosses the
   socket. `worker` and `orchestrator` get `status`, `list_meta`, `resolve_slots`; the
   worker also `touch`, `seal`, `unseal` (it executes approved drafts).
5. **vaultd owns its storage**: `vault_meta`, `vault_item`, `vault_blob`, `vault_slot`,
   through psycopg directly. It imports only stdlib-only modules of core
   (`contracts`, `clock`): SQLAlchemy does not fit next to a 256 MiB KDF in a 320 MB
   container. The `passkey` table is the app's view (labels, login); the keys approvals are
   checked against are sealed in `vault_meta.passkey_pin`. `vault_slot` has no FK to
   `upstream`, so vaultd never depends on the order the app writes its rows in.
6. **`SecretResolver` and `SecretSink` are unchanged**; the real implementation is
   `selfmcp_core.vault_secrets.VaultSecrets` over any `VaultClient` (real UDS client or
   `FakeVault`). A ref is the slot name, the bound item id or `<item>#<field>`. An
   unreachable vaultd reads as `VaultLocked` for a call. `locked` stays a plain attribute
   because `tiering.view.vault_state` reads it without I/O. The fresh-item rule (#19) is in
   the schema: `bind_slot` refuses output slots, `set_slot`/`write_output` write only into
   `core_created` items, which cannot be edited by hand.
7. **Relay to the AI client without breaking providers** (carried, ADR 0039 #5):
   `ToolResult.input_required: InputRequest | None` and `CallContext.can_elicit` /
   `input_response`. `ToolProvider.call` keeps its signature; a provider that never asks
   is untouched. Policy (trust + owner toggle, signed `request_state`) stays in
   `gateway/elicit_relay.py`.
8. **Scope split is a pure rule set** (`contracts/scopes.py`): `required_scopes(ToolNeeds)`
   returns groups that must all be met — the M1 effect gate plus `msg:read` for
   `sensitive_output`, `vault:use` for `$secret`, and per-tool scopes. `connectors:write`
   joins `mcp` and the Full preset; `admin` is never grantable to a client; `device:facts`
   only alone. A parity test proves it equals `server/auth/scopes.allows` wherever M1 could
   express the case. `server/auth/scopes.py` is not edited here: WS-Gateway moves the
   dispatcher over.
9. **Inbox table holds only what has no home**: upstream questions (replacing the
   `settings` rows of ADR 0036) and notices. Drafts stay in `outbox`, update proposals in
   `connector_update`; the panel reads all three. A partial unique index on `dedupe_key`
   while pending replaces the advisory lock of ADR 0036.
10. **Migration 0005, expand-only.** Tables: `vault_meta` (single row, check constraint),
    `vault_item`, `vault_blob`, `vault_slot`, `passkey`, `approval`, `panel_session`,
    `inbox_item`, `push_subscription`, `upstream_oauth_state`, `connection_network` (IMP-9:
    network prefixes, never full addresses). Columns: `outbox` (instance, principal, tool
    name and definition hash at draft time, title, key id, taint, approval, attempts,
    notice times), `tool_catalog.sensitive_output`, `client_connection.{taint_reason,
    preset}`. Existing rows get defaults; nothing is dropped or rewritten.
11. **Dependencies, locked once for M3.** `packages/vaultd` is a workspace member
    (`cryptography`, `argon2-cffi`, `pynacl` for `sodium_mlock`/`sodium_memzero`, `webauthn`
    3.x, `pyotp`, `mnemonic`, `psycopg`). Server gains `webauthn` and `selfmcp-vaultd` (the
    client); the app image copies `packages/vaultd`. Dev group gains `playwright`; the eval
    package has a `web` extra for the claude.ai runner. **Not added:** `pywebpush` (pulls
    aiohttp and requests; Web Push is RFC 8291 + VAPID on `cryptography` and `httpx`, both
    present), a GeoIP database (the IMP-9 alert compares network prefixes), `authlib`
    (the upstream OAuth client is PKCE over `httpx`). Browsers are not vendored:
    `make playwright-install`; tests marked `browser` skip without Chromium and fail under
    `SELFMCP_REQUIRE_BROWSER=1`.
12. **Fakes model policy, not cryptography.** `FakeAuthenticator` signs with an HMAC key
    that doubles as its "public key"; `FakeApprovals` and `FakeVault` verify it the same
    way, so a token is accepted by the fake vault exactly when the real pair would accept
    it (pinned key, user verification, right action and target, unused, unexpired).
    `FakeVault.as_role(...)` enforces `RPC_METHODS`, and its relock follows the injected
    clock (inactivity and absolute lifetime) for time-travel tests.

## Why
Putting the role table, the challenge formula and the scope rules in importable data lets
the daemon, the client, the app and every fake share one definition, and makes the
forbidden cases (a worker revealing, an app-only "approved", an output written into an
owner item, a guest passing a scope gate) fail in the fakes the same way they must fail
in production.

## What others consume
| Workstream | Uses |
|---|---|
| WS-Vault | `contracts.vault` (implement `VaultClient` as `selfmcp_vaultd.client`, serve `RPC_METHODS`), `challenge_digest`, `ApprovalToken.from_wire`, tables `vault_*` |
| WS-Approve | `ApprovalService`, `PanelSessions`, tables `approval`, `passkey`, `panel_session`; `testing.browser.passkey_page`; `packages/server/tests/approvals/test_webauthn_smoke.py` as the reference |
| WS-Gateway | `OutboxAdmin`, `Approval.from_token`, `TaintTracker`, `contracts.scopes`, `ToolDef.sensitive_output`, `ToolResult.input_required`, `Inbox`, outbox columns, `inbox_item` |
| WS-Panel | `Inbox`, `PanelSessions`, `VaultClient.status`/`unlock`/`lock`, `push_subscription`, scopes presets |
| WS-UpOAuth | `upstream_oauth_state`, `VaultClient.seal`, `SecretSink.write_output` |
| All | `FakeServices.build()` now carries `passkey`, `approvals`, `vault`, `inbox`, `taint`, `panel_sessions` |

## Not done here
The daemon, its client, the approve page, the real outbox, the panel, the dispatcher's move
to `contracts.scopes`, moving ADR 0036 rows into `inbox_item`, and CI steps that install a
browser. `VaultClient` has no blob methods: `blob_put`/`blob_get` are in the schema and get
a streaming helper from WS-Vault.

## Results (dev Mac, 2026-12-03)
| Command | Result |
|---|---|
| `uv run ruff check .` | ok |
| `uv run mypy packages` | ok, 247 files (fakes are proven against the protocols under `TYPE_CHECKING`) |
| `uv run python tools/check_licenses.py` | ok |
| `SELFMCP_REQUIRE_DB=1 … uv run pytest packages connectors -q` | 2081 passed, 3 skipped |
| `uv run pytest tests/integration -q -m "m1 or m2a or m2b"` | 42 passed, 1 skipped (needs the fake VPS firewall) |
| `selfmcp db upgrade` + `selfmcp db check` | clean at `0005_m3_vault_approvals_panel` |
| `uv run pytest packages -q -m m3` | 62 passed (incl. the Chromium virtual-authenticator smoke test) |
