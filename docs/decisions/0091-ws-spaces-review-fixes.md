# 0091 — WS-Spaces review fixes: guest drafts and jobs carry their link, owner posts to guests are held under taint

Date: 2026-12-04. Status: accepted. Builds on ADR 0088 (G16, G18, G22), 0089, 0090.

## Context
The WS-Spaces review found that G16 and G22 held only in tests that seeded rows by hand:
guest drafts were stored without `outbox.link_id` and guest jobs without
`job.principal_id`, so revoke rejected and interrupted nothing in production and the
per-link draft budget always counted zero. It also found ways for guest text to reach the
owner's AI unwrapped (a move, a failed provenance mark) and for a tainted owner connection
to carry data to guests (thread posts, writes into shared folders).

## Decisions
1. **Guest drafts carry their link.** `DraftRow.link_id` is written from
   `ctx.principal.link_id` for guest principals. Revoke rejects by it, the budget counts by
   it. Approve refuses (and rejects) a guest draft whose link is no longer active (revoked,
   expired, space archived) or that has no link: defence in depth behind the revoke
   transaction.
2. **Guest jobs carry their principal and their task.** `create_job` stores
   `principal_id`; the dispatcher hands every guest call's task to the link registry at
   once (foreground and background), so revoke cancels it. `finish_job` only finishes a
   `running` job: an `interrupted` one keeps its status and a late result is dropped.
3. **Owner output that guests read counts as leaving the server.** `spaces_thread_post`
   stays effect `write` (an untainted owner posts without friction) but is in
   `taint.GUEST_VISIBLE_TOOLS`: while the connection is tainted it becomes an owner draft,
   like a send. `NotesGuard` refuses an owner `notes_write`/`notes_move` into a path that a
   notes item of a space with an active, notes-sharing link covers (case-folded) while the
   connection is tainted; the owner writes from a fresh connection, the notes viewer or the
   panel. Refused, not drafted: a notes draft would show content the owner cannot review
   well on the approve page. This replaces the earlier "thread_post is write" wording.
4. **Provenance survives a move.** `NotesGuard` copies the guest mark to the destination
   before the move (refused if that fails) and reconciles with the stored spelling after
   it; if that fails the move is undone. The source mark stays (over-marking is the safe
   side).
5. **A guest note never exists unmarked.** `GuestNotes.write(mark=...)` marks the path
   inside the notes lock before the file is written (commit `pending`), then again with the
   commit id. No provenance store, or a failing first mark: nothing is written.
6. **One guest notes path.** Guests never reach the notes module (it refuses them), so the
   guest side of `NotesGuard` was removed; `guest_front.notes.GuestNotes` is the only
   implementation of scope, G8 front matter (real YAML) and marking.
7. **Guest-chosen names are quoted.** In owner `notes_read`/`notes_search`/`notes_list`
   output a guest-marked path is inside the quoted block; a folder is flagged when any live
   guest mark is under it.
8. **Budgets are atomic per link in the one worker.** `Spaces.draft_slot(scope)` holds a
   per-link lock around the budget check and the call that inserts the draft; thread posts
   count and insert under a per-author lock. A second worker needs a database lock.
9. **Free destinations, wider net.** The argument-name check also catches base, target,
   address, addr, ip, dsn, proxy, origin, connection, relay, smtp, socket, remote, registry,
   bucket, sink, forward (camelCase split).
10. **Rotate closes streams.** `rotate` cuts streams opened with the old token. Guests who
    already signed in keep their session (same link, same guests, G1); to cut a guest off
    the owner revokes. The Share screen should say so.

## Not done, and why
- **`delegation_approval` is checked by the panel only** (passkey route, ADR 0089); the
  module requires a non-empty id. The panel is the only caller that can create links.
- **Bare link tokens are not prefixed.** Tokens leave the server only inside `/s/<token>`,
  which the logger and Caddy rewrite; a prefix changes the guest-auth and panel contracts
  owned by other workstreams. Open item for M7 hardening.
- **Allow-by-declaration for secret pairing** (manifest says "fixed destination") needs a
  manifest field; the name list stays until then. Open item.
- **G10 search filter inside the index query** is done in `GuestNotes` for guests; the
  owner-side `NotesGuard` does no search filtering (owners see everything).
- An owner agent that repeats guest text in its own thread post is "OWNER's AI" content;
  decision 3 holds that post for approval only while the connection is tainted, which a
  read of guest text causes.

## Why
Revoke and budgets must hold on the production path, not on seeded rows; the tests now go
through the real dispatcher, outbox and job store on Postgres
(`tests/integration/spaces/test_spaces_guest_e2e_pg.py`).
