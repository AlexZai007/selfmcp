# 0090 — WS-GuestFront + guest sign-in implementation

Date: 2026-12-04. Status: accepted. Builds on ADR 0088 (guest critique resolution).

## Context
M7 needs the `/s/<token>` guest MCP endpoint and optional login for links that require it,
with the guarantees of ARCH §15A and IMP-4/5/6/10, on one alpha worker.

## Decisions
1. **Guest gating lives in the shared dispatcher** (`_dispatch_guest`), not in a copy of it:
   guest calls go through the same `CallContext`, call log and outbox. Order: reserved and
   never-for-guests names, builtin providers (never grantable), `scope_for` on every call,
   `tool_verdict`, each `$secret` checked with `secret_allowed(item, tool)`, slots, then a
   `draft` verdict becomes an owner draft (tainted) and nothing else runs. Unknown names
   answer "not available in this space" without name repair (no existence oracle).
2. **Owner `permissions.yaml` default does not apply to guests**: explicit rules still narrow
   a guest, sensitive paths stay denied; the default write `none` would make every write
   grant useless. Guest notes go through `guest_front/notes.py` (scoped search in the index
   query, history limited to in-scope commits, commit author `guest:<id> via SelfMCP`).
3. **Guest OAuth AS under the link** (`/s/<token>/oauth/*`, path-inserted well-known
   documents). Dynamic registration is stateless (client id = server-key signature over link
   id + redirect URIs); no CIMD for guests. The authorize transaction and auth code are
   signed blobs bound to a browser cookie hash; auth-code single use is an in-process jti
   set. Code by mail, 8 digits, 10 minutes, 5 attempts, typed in the starting browser only.
   Allow-list misses get the same next page and no mail. Tokens `smcp_gat_`/`smcp_grt_`,
   expiry capped at the link expiry, refresh rotation with reuse = family revoked.
4. **In-process state** (quotas, unknown-token limiter, auth-code jti set, open streams) is
   accepted for alpha: one worker (ARCH §17). A second worker needs Postgres-backed copies.
5. **Revoke within 1 s**: every guest request runs in a cancel scope registered with the
   spaces module's link registry; `revoke` cancels them and the next request 404s because
   the link is resolved per request (no caching).
6. **Token never logged, three layers**: the JSON log formatter rewrites `/s/<segment>` to
   `/s/?` in messages, exceptions and fields; the scrubber knows `smcp_gat_`/`smcp_grt_`;
   Caddy's access log uses one combined URI regexp (`(/s/)[^/?#]+|\?.*` -> `${1}?`) because
   caddy 2.10 allows one filter per field and has no `multi_regexp`.
7. Guest front reads the M7 slots through `guest_front/deps.py`, so it works with the bare
   `SpaceService` fakes and with the spaces module object.

## Why
One dispatch path keeps the audit, outbox and secret rules identical for owner and guest;
signed stateless artifacts keep the guest AS small with no extra tables beyond ADR 0088's.
