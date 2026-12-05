# modules/spaces (WS-Spaces, M7)

Purpose: spaces and guest share links (ARCH §15A; ADR 0088, 0091; critique G1–G30): owner
setup, the guest scope, revoke, the shared thread and note provenance on the owner side.

Interface (`register(ctx)`; slot `spaces` = `SpacesModule`, delegating the `SpaceService`
calls; slots `thread`, `provenance`, `link_registry`; `get_module(ctx)`):
- `service` = `Spaces`: `scope_for` (read on every call), `resolve_link` (one `LinkGone`),
  `revoke` (one transaction: link, guest tokens, drafts by `outbox.link_id` -> `rejected`,
  jobs by `job.principal_id` -> `interrupted`; then `LinkRegistry` closes streams and
  cancels guest call tasks). Owner setup: `create_space`, `add_item`/`remove_item`,
  `create_link`, `rotate` (closes streams), `renew`, `set_require_login`, `archive_space`;
  `draft_slot` + `check_draft_budget` (atomic per link), `guest_readable_note`, owner views
  (`guests`, `guest_paths`, `guest_origin`, `activity` = guest `tool_call` rows, ADR 0093).
- `thread` = `ThreadService`: author from the credential, guest limits (atomic per author),
  guest messages wrapped for every reader.
- `provenance` = `RepoProvenanceStore` (`mark`, `lookup`, `lookup_under`, `carry`, `clear`).
  `NotesGuard` wraps the builtin notes provider for the owner: guest text and names wrapped
  + taint, moves carry the mark, tainted writes into shared folders refused. Guests never
  use it (guest notes: `guest_front.notes.GuestNotes`).
- Owner tools (`SpacesProvider`): `spaces_list`, `spaces_thread_read`, `spaces_thread_post`
  (a draft while the connection is tainted, `gateway/taint.py`).
- Storage: `SqlSpaceRepo` (Postgres, 0011 tables) or `MemorySpaceRepo` (fakes; refused in prod).

Test: `uv run pytest packages/server/tests/spaces -q`; Postgres (incl. end to end through
the dispatcher, outbox and jobs): `SELFMCP_TEST_DATABASE_URL=... uv run pytest
tests/integration/spaces -m m7 -q`.
