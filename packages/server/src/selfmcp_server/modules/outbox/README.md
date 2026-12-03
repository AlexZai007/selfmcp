# modules/outbox (WS-Gateway, M3)

Purpose: `send`-effect calls, and calls held by session taint, become drafts; a draft goes
out only after the owner's human factor (ARCH §7.1, §7.2; ADR 0041).
Interface: slot `outbox` = `OutboxService` (`contracts.OutboxAdmin`): `create_draft`,
`approve(draft_id, Approval)`, `reject(draft_id, via=)`, `get`, `list`, `preview`, `sweep`,
`reject_for_connection`, `pending_result(draft)` (the model-facing "NOT SENT YET").
- **Approve** needs `Approval.from_token(token)` for `("draft.approve", id)`, consumed right
  before the send. Factor-free CLI approval only in the dev/test profiles; elsewhere the
  CLI asks for an authenticator code. A revoked connection's drafts are rejected.
- **Preview** = every argument in full, scrubbed (`SELFMCP_OUTBOX_PREVIEW_CHARS`, 20 000).
  Longer drafts are flagged `truncated` and cannot be approved; `redacted` marks hidden
  secret-shaped values. Args and preview are sealed per draft id (key file or vaultd,
  `SELFMCP_OUTBOX_SEAL`); stored args keep `$secret` refs, never values.
- **Send** runs in its own task (a closed tab does not cancel it) with a hard timeout
  (`SELFMCP_OUTBOX_SEND_TIMEOUT_S`, 15 min); a late outcome replaces `interrupted`.
- **Idempotency**: a repeated call returns the pending draft; approve is compare-and-set
  with the expiry in the same UPDATE; a send ledger outside Postgres
  (`<data_dir>/outbox/sent`) stops a resend after an in-place database restore; a restore
  to a fresh host must restore that folder too (M6).
- **Expiry**: 24 h. `sweep` (every `SELFMCP_OUTBOX_SWEEP_S`, app process) expires, closes
  lost sends and revoked connections' drafts, and tells the owner once before and once at
  expiry: Inbox notice + notify sinks.
- Provides slot `inbox` (`inbox.py`: `PgInbox` over `inbox_item`) when nobody else does;
  reads `approvals` and `vault` from their slots or modules.

Files: `service`, `store`, `crypto`, `ledger`, `inbox`, `settings`, `cli` (`.py`).
CLI: `selfmcp outbox list|show ID|approve ID|reject ID|sweep`.
Test: `uv run pytest packages/server/tests/outbox packages/server/tests/gateway -q`;
with the test DB: `uv run pytest tests/integration/gateway -m "m3 and gateway" -q`.
