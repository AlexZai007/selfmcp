# 0092 — WS-GuestFront + Auth review fixes

Date: 2026-12-04. Status: accepted. Builds on ADR 0088, 0090, 0091.

## Context
The review of WS-GuestFront + Auth found that revoke left guest drafts approvable and
running guest calls alive, that the per-link draft caps never fired, that guest sign-in
could be phished with a forwarded authorize URL, and several smaller gaps (declared upload
type trusted, owner rules visible through write errors, single-note search over the
parent folder, unbounded in-process maps, tests that asserted less than they claimed).
The outbox `link_id` / job `principal_id` writes and the dispatcher's task hook are ADR
0091 (WS-Spaces); this ADR covers the guest front, guest sign-in and the in-memory stack.

## Decisions
1. **Memory stack matches Postgres.** When spaces and outbox both run in memory,
   `MemorySpaceRepo.drafts` is bound to the outbox `MemoryDraftStore`: revoke rejects the
   link's pending drafts by `link_id` (and marks the link dead for approve), the budget
   counts them. The guest front also keeps its in-process pending/day count as a second
   check.
2. **Revoke cancels the running call, not only the stream.** Tested end to end over HTTP:
   the upstream handler sees `CancelledError`, a delegated send is not sent. Guest-native
   tools (notes, thread, files) are not cancelled mid-way: they are short, local and
   commit under the notes lock; cutting them could leave a half-written note.
3. **Sign-in names who gets the access** (G24). The e-mail and code pages show the
   redirect host ("an app on this computer" for loopback) and say to close the page if
   someone sent it. Not chosen: a known-client allow-list for redirect URIs, since guests
   use any MCP client and the list would need upkeep; the page text is the alpha control.
4. **Uploads are typed by their bytes** (G11): PNG/JPEG/GIF/WebP by magic, else
   `application/octet-stream`; executables, `#!` scripts and leading HTML/SVG/XML markup
   are refused. The space's file quota is the sum of its stored files (survives restarts).
5. **Owner rules stay invisible.** A guest write to a path the owner's rules hide answers
   `not_found`, like a path outside the space. A single shared note is searched in its own
   text, never through a query over its parent folder.
6. **Bounded in-process state.** Quota windows are at most one day and swept when idle;
   per-guest read marks and draft-id lists are capped (10 000 guests, 100 ids); the link
   token is registered with the scrubber once per token. Revoked tokens stay redacted
   (removing them buys nothing and needs a scrubber API change).
7. **Accepted trade-off:** the unknown-token limiter runs before the token is parsed, per
   IP. Guests behind the same NAT as a scanner can get 429 for up to a minute. Keying it
   on anything the client sends would let a scanner dodge it; alpha keeps the per-IP key.

## Why
Revoke and budgets must hold on every store the stack can run on, and every claim in PLAN
must be backed by a test that fails when the behaviour is missing.
