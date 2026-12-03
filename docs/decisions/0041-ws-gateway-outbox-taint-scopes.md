# 0041 — WS-Gateway (M3): real outbox, session taint, scope split in the dispatcher

Date: 2026-12-03. Status: accepted (done locally). Implements PLAN M3 "outbox real
(encrypted args/preview, idempotency, expiry notice); scopes split + consent presets +
per-connection upstream allow-list; session taint (incl. `sensitive_output` hints)".
Touches ARCH §4.10, §5.3, §7.2. Builds on ADR 0040 (contracts), 0020 (#15, #16), 0021.

## Context
M1 left an outbox stub approved from the CLI, one coarse effect gate, and no taint. ADR 0040
landed the contracts (`ApprovalService`, `OutboxAdmin`, `TaintTracker`, `contracts.scopes`)
and the columns; nothing used them.

## Decisions
1. **A draft is approved only with a consumed `ApprovalToken`.** `OutboxService.approve`
   checks that the token covers `("draft.approve", draft_id)`, then calls
   `ApprovalService.consume` right before the `pending → sending` compare-and-set. An
   `Approval` that claims `passkey`/`totp` without a token is refused
   (`approval_required`). Factor-free `method="cli"` works only in the `dev` and `test`
   profiles (`SELFMCP_OUTBOX_ALLOW_CLI=false` turns it off there too). In every other
   profile the switch is ignored: `selfmcp outbox approve` asks for the owner's
   authenticator code and goes through `ApprovalService` like the page. Rejecting needs no
   factor (it never sends), and the row records a factor only when a token for this draft
   came with it; otherwise it records where the reject came from (`panel`, `cli`).
2. **Two sealing sources, recorded per row** (`outbox.key_id`): the key file (`outbox.key`)
   and vaultd (`VaultClient.seal("outbox", aad=draft_id, …)`, server-key class, so drafts
   are created and sent while the vault is locked). `SELFMCP_OUTBOX_SEAL=auto` picks vaultd
   when a vault client is provided. A row is opened with the source that sealed it; an
   unknown source fails closed (`key_unavailable`). Previews are scrubbed before sealing
   and bound to their draft id.
   **The preview holds every argument in full** (up to `SELFMCP_OUTBOX_PREVIEW_CHARS`,
   20 000): the owner approves what the page shows, so nothing may hide behind a cut. A
   longer draft is stored with `truncated` + `hidden_chars` and cannot be approved
   (`preview_incomplete`) unless `SELFMCP_OUTBOX_APPROVE_TRUNCATED=1`; `redacted` is set
   when the scrubber hid a secret-shaped value, and the approve page says so.
3. **Idempotency in three layers.**
   - *Creation:* `idempotency_key = <HMAC of connection, principal, catalog id, def hash,
     canonical args>.<draft id>`. The same call repeated while its draft is pending returns
     that draft (Postgres: advisory lock per digest, so concurrent retries make one row).
     The digest is keyed, so the column does not confirm a guessed message.
   - *Approval:* the compare-and-set with the expiry in the same `UPDATE` (M1), plus the
     single-use token.
   - *After a database restore (O25):* a **send ledger outside Postgres**
     (`<data_dir>/outbox/sent`, one exclusive-create marker per idempotency key, pruned
     after 90 days). A draft that is `pending` again but already has a marker is closed as
     `failed` / `already_attempted`, never sent twice. A send refused before any upstream
     call (tool changed, upstream gone, vault locked) releases its marker; a locked vault
     puts the draft back to `pending` for a new approval.
     *Limit:* the markers live on the app data volume. They survive a database restore in
     place, **not** a restore to a fresh host unless that volume is restored too. Carried
     to M6: back up `<data_dir>/outbox/sent` with the database, or expire every draft older
     than the snapshot on restore.
4. **A draft is pinned to the tool definition.** `def_hash` and `exposed_name` are stored at
   draft time; `execute_draft` refuses a changed hash as it already refused a changed
   catalog id (`tool_changed`).
5. **Expiry is a sweep, and every notice is claimed once.** `OutboxService.sweep` (app
   process, every `SELFMCP_OUTBOX_SWEEP_S` = 60 s; `selfmcp outbox sweep` by hand) expires
   due drafts, closes sends that lost their process (`interrupted`), and tells the owner
   one hour before expiry and at expiry: an Inbox notice (`draft.expiring`,
   `draft.expired`, ids and the core-written title only) and the notify sinks
   (`draft_expiring` / `draft_expired` of ADR 0035, title + deep link). Each notice is
   claimed by `UPDATE … WHERE …_notified_at IS NULL`, so two processes send one. A failing
   sink or Inbox never stops the sweep.
6. **Drafts still execute in the process that approves them**, not in a procrastinate job:
   the dispatcher, its providers and secret injection live in the app (ARCH §5.7, one web
   worker). The send runs in **its own task** with a hard timeout
   (`SELFMCP_OUTBOX_SEND_TIMEOUT_S`, 15 min) that is always shorter than the sweep's
   `sending` limit: a closed tab or proxy timeout does not cancel it, a hung upstream does
   not hold it, and an outcome that arrives after the sweep said `interrupted` replaces
   that verdict (the ledger marker proves the send was this process's). Shutdown cancels
   sends in flight and stores them as `interrupted`.
   **A revoked connection's drafts never go out:** `approve` checks
   `client_connection.revoked_at` before the factor is spent, and the sweep closes what is
   left (`rejected` / `connection_revoked`). A draft still executes as a synthesized owner
   principal: it was approved by the owner, not by the connection.
7. **Session taint lives in `gateway/taint.py` as two pure rules.** `source(entry,
   provider, result)`: `sensitive_output` entries, the builtin `vault_reveal` /
   `vault_totp` / `events_recent`, and a builtin result flagged `sensitive` (notes).
   `must_draft(entry, provider)` while tainted: scaffold writes; `write` on any non-builtin
   upstream; every call to a networked `community`/`user`/`ai` instance. A provider that
   does not state its trust (M1 remote upstreams) or its egress is treated as networked and
   untrusted. Taint lasts 10 min from the last sensitive read, is kept in memory and in
   `client_connection.tainted_until` / `taint_reason`, and is read from the table once per
   process. A held call becomes a draft with `tainted = true` ("NOT DONE YET"), approved
   like a send. Only owners are tracked; guests never pass the gate.
   *At the edges:* the result is judged before `finalize` (the too-large replacement drops
   the `sensitive` flag but keeps a text preview); a builtin call that went to the
   background is judged again when its job finishes; the result of an executed draft is
   judged when `status(draft_id)` hands it to the model; a send drafted while the session
   is tainted is flagged so the approve page warns.
   *`sensitive_output` is carried, not assumed:* manifest hint (raise-only at every trust
   level) → `ToolDef` in `connectors/provider.py` → `EntryFields` → the
   `tool_catalog.sensitive_output` column → `CatalogEntry`. A re-list never lowers it; it
   is part of `def_hash` only when set, so existing hashes did not change and raising or
   dropping the hint is a definition change. Connector providers also state `egress`
   (`remote` sources count as networked).
8. **One scope gate for calling and for seeing.** `server/auth/scopes.py` now delegates to
   `contracts.scopes`; `entry_allowed` / `entry_missing` build `ToolNeeds` from a catalog
   entry (effect, namespace, `sensitive_output`, the tool's own scope by exposed name,
   native name or `<namespace>_<name>`). `tiering.visibility.can_see` and the dispatcher
   both use it, so a connection without `msg:read` neither sees nor calls
   `sensitive_output` tools. The denial names the missing scopes and "panel → Connections"
   only for an owner connection whose allow-list covers the upstream; otherwise the bare
   answer (F1).
9. **Consent presets: Full assistant, Read-only, Custom.** Custom is a set of ticked
   granular scopes on the consent page (never `mcp`, `admin`, `device:facts`), carried
   signed into the device-picker step and still narrowed by the client's request. Static
   tokens take `--scopes custom --scope … --upstream …`. The chosen preset is stored in
   `client_connection.preset`. `grant` intersects the request with the *expanded* allowed
   set, so `tools` covers a request for `tools:read`.
10. **The upstream allow-list is set on the OAuth consent page too** ("Only these
   connectors"): parsed on step 1, carried signed through the device step, stored in
   `auth_code.upstream_allow` (migration 0006, expand-only) and copied to
   `client_connection.upstream_allow` at the code exchange.
11. **Wiring.** `Services` has the slots `approvals`, `vault`, `inbox`, `taint`,
   `panel_sessions`; the vault, approvals and panel modules are in `DEFAULT_MODULES`. The
   outbox finds the approvals service and the vaultd client through the slot or the
   module's own record, provides a Postgres `Inbox` for notices (`inbox_item`) when no
   other module does, and words the tool result for what works on this server: approve
   link, CLI in dev, or "approvals are not available" (never a command prod refuses).

## Why
The outbox is the last gate before the owner's name is used; each layer above closes one
way a draft could go out without the human or twice. Taint rules are pure so that the
table of cases is a test, and unknown providers fail towards "ask the owner".

## Residual risk
A process with the app's database, key files and environment (`docker exec` into the app
container, or a shell on the host in Local mode, which the AI client may have) can do what
the app can: run the CLI with `SELFMCP_ENV=dev`, or write to `outbox` directly. No check
inside that process stops it. What holds: no env switch enables factor-free approval in a
non-dev profile, the model-facing surface (tools, notify sinks, the approve page without
a proof) cannot approve, and vault values stay behind vaultd. Host access is the boundary.

## Not done here
- The approve page clips each argument at 400 characters with "N more characters not
  shown" (WS-Approve); the full text is in the sealed preview (`selfmcp outbox show`,
  panel). A scrollable full view on `/i/<id>` belongs to WS-Approve.
- Widening a connection later (`connection.widen` approval) belongs to the panel.
- The send ledger in backups / restore (M6, see 3).

## Results (dev Mac, 2026-12-03, after the critic pass)
| Command | Result |
|---|---|
| `uv run pytest packages/server/tests/outbox packages/server/tests/gateway -q` | green |
| `uv run pytest packages/server/tests/auth packages/server/tests/devices packages/server/tests/test_app.py -q` (with DB) | green |
| `uv run pytest tests/integration/gateway -q` (Postgres + remote fixture) | green, incl. `create_app()` with the shipped module list in the prod profile: draft approved with an authenticator code on `/i/<id>`, nothing assigned by hand |
| `uv run mypy packages/server` | no issues |
