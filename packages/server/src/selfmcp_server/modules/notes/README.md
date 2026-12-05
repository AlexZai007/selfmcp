# modules/notes (WS5)

Purpose: the owner's Markdown notes in a git repo (`$SELFMCP_DATA_DIR/notes`), exposed as
builtin tools. Every write = one commit, author `"<client label> via SelfMCP"` (ARCH §8).

Interface:
- `register(ctx)` adds `NotesProvider` (namespace `notes`, `kind="builtin"`): `notes_search`,
  `notes_read`, `notes_list`, `notes_history` (read); `notes_write` (create/replace/append/
  patch), `notes_move`, `notes_delete` (a folder with `recursive: true`, ADR 0097),
  `notes_revert` (write). Write results carry
  `structured["note_commit"]` (the dispatcher copies it to `CallOutcome.note_commit`);
  errors are `isError` with `structured["error"]` = stable code.
- `PathValidator` (`paths.py`): rejects `..`, absolute, dot components (`.git`, `.selfmcp`),
  Windows device names, `:`, control/forbidden chars, symlinks, root escapes.
- `.selfmcp/permissions.yaml` (`permissions.py`): longest prefix, field by field; read
  `all|none|[who]`, write `all|none|append|[who]`, `sensitive`. Created with a default on first
  start (`AI/` writable, `Inbox/` append, `Private/` hidden). Invalid file = deny all.
  Prefixes match case-insensitively; paths map to their stored spelling (ADR 0010).
- Index (`index.py`): `note_chunk` FTS (simple+russian+english, prefix match) or in-memory
  with fakes; updated inline after each commit, rebuilt when HEAD or permissions drift.
- CLI: `selfmcp notes init`, `selfmcp notes reindex`.
- Settings: `SELFMCP_NOTES_DIR`, `_INDEX` (auto|postgres|memory), `_GIT_BIN`,
  `_MAX_WRITE_BYTES`, `_MAX_READ_CHARS`. Needs the `git` CLI.

Test:
- `uv run pytest packages/server/tests/notes -q` (git required; Postgres tests skip)
- with DB: `SELFMCP_TEST_DATABASE_URL=postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp
  uv run pytest packages/server/tests/notes -q`
