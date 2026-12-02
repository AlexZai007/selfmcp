# modules/outbox (WS4, M1 stub)

Purpose: `send`-effect calls become drafts the owner must approve (ARCH §7.2). M1 approval
is the CLI; M2 replaces it with passkey/TOTP approvals and the approve page.

Interface: slot `outbox` = `OutboxService` (`create_draft`, `approve(draft_id, Approval)`,
`get`, `list`, `preview`, `connection_of`). `pending_result(draft)` builds the model-facing "NOT SENT YET"
result. Execution goes through the dispatcher's `execute_draft` (secrets re-injected).
- Args/preview sealed with AES-GCM (`<data_dir>/secrets/outbox.key` or `SELFMCP_OUTBOX_KEY`);
  stored args keep `$secret` refs, never values.
- Approve is compare-and-set `pending -> sending` (expiry checked in the same UPDATE): a
  draft never executes twice. Not executed if its catalog entry is no longer active or the
  name now points at another entry (`failed`, code `tool_changed`). A send that was cancelled
  or whose process died (`sending` > 16 min) reads as `failed`, code `interrupted`.
- Drafts expire after 24 h (`SELFMCP_OUTBOX_TTL_S`).

CLI: `selfmcp outbox list [--status pending|all]`, `show ID`, `approve ID`, `reject ID`.
Test: covered by `packages/server/tests/gateway` and `tests/integration/gateway`.
