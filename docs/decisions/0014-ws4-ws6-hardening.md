# 0014 — WS4/WS6 hardening after review

Date: 2026-12-03. Status: implemented (M1). Amends 0008. Touches ARCHITECTURE §4.5, §4.6,
§7.2, §12.1.

## Context
An independent review of the gateway, outbox stub and call log found: one bad row could
block the call log forever; any `$secret` ref could be sent to any upstream; an approved
draft could run against a changed tool or stay `sending` forever; the legacy protocol era
was untested.

## Decisions
1. **Secret refs are deny by default.** The gateway wraps whatever fills the `secrets` slot in
   `BoundSecretResolver`. A ref reaches an upstream only if `SELFMCP_GATEWAY_SECRET_BINDINGS`
   lists that upstream for it, or the ref is named after the upstream (`<ns>/...` or
   `u_<ns>/...`). This applies to argument slots and header secrets. Unbound ->
   `secret_not_allowed`, checked before any value is looked up. M2 vaultd keeps the same rule
   with `vault_item.bound_upstreams` (ARCH §6.5).
2. **Postgres-safe values.** NUL is replaced (U+FFFD) in every call log string, job
   result/error, `upstream.last_error` and draft result; `tool` and `error_code` are capped
   at 200 chars. If a batch insert still fails with a data error (SQLSTATE class 22/23), the
   writer retries row by row and drops, counts (`rejected`) and logs the rows that fail.
   Connection or schema errors keep every row queued, as before.
3. **Approved drafts run only against the definition the owner saw.** `execute_draft` gets the
   draft's `catalog_id` and refuses (`failed`, code `tool_changed`) unless the entry is
   `active` and has that id. The `pending -> sending` UPDATE also checks `expires_at > now`.
4. **No draft stays `sending`.** A cancelled send is marked `failed` with code `interrupted`;
   a `sending` row older than 16 min (hard timeout + margin, its process died) reads the
   same. The model is told the outcome is unknown, not "not sent".
5. **Draft status follows the job rule**: a non-owner sees only drafts of its own connection.
6. **Header secrets that cannot be resolved are not upstream failures**: no breaker count;
   the model gets `vault_locked` or `secret_not_allowed`.
7. **Call log latency budget**: `record()` does no I/O. The test keeps GC on and asserts
   p99 < 1 ms and max < 50 ms; the "never blocked > 5 ms" target excludes GC pauses.
8. **Legacy era is tested** with the remote fixture in `legacy_only` mode (no
   `server/discover`; `list_changed` sent on each legacy session).

## Not done in M1 (adds to 0008)
- Hard timeout per catalog entry: M1 uses only the global `SELFMCP_GATEWAY_HARD_TIMEOUT_S`;
  `CatalogEntry` has no timeout field yet. `long_running` is carried but not used.
- Binary results are returned inline when under the 200 KB cap; moving any binary to the
  files store (ARCH §4.6) waits for M4.
- Tool descriptions with NUL from an upstream are the catalog's to clean (WS3).
