# 0006 — WS5 notes: tool semantics, index timing, permissions bootstrap

Date: 2026-12-03. Status: implemented by WS5 (M1). Touches ARCHITECTURE §8.1–§8.3, PLAN M1 WS5.

## Context
ARCH §8 fixes storage, commit identity, permissions and the tool list, but leaves several
mechanics open. WS5 had to choose them to meet the PLAN acceptance tests.

## Decisions
1. **Index updated inline, not by a worker job.** After each commit the changed paths are
   re-chunked and written to `note_chunk` in the same request (under the writer lock), so a
   note is searchable as soon as `notes_write` returns. A marker
   `<HEAD sha>:<permissions fingerprint>` in `settings` (`notes.index_marker`) detects drift
   (out-of-band commits, permission edits) and triggers a full rebuild on the next search.
   Index failures never fail a write; search then returns `search_unavailable`.
2. **`read: none` is enforced twice**: those paths are never indexed, and every search hit,
   read, list and history call is filtered per principal. Hidden notes answer `not_found`,
   exactly like missing ones; permission is checked before existence.
3. **Write modes.** `create` fails if the note exists; `replace` fails if it does not;
   `append` creates or appends; `patch` takes `old_text` (must occur exactly once) and
   replaces it with `content`. Identical content = no commit, `changed: false`.
   `.md` is added when the path has no extension; only `.md/.markdown/.txt` are writable.
4. **Append-only folders** allow `create` (new note) and `append`; `replace`, `patch`, moves
   and reverts touching them are refused (`append_only`). A caller who cannot read a path
   can never write it.
5. **`notes_revert(sha)` = `git revert` of one single-parent commit**, committed with the
   caller as author. It needs full write permission on every path the commit touched; on a
   conflict with later edits it aborts cleanly (`conflict`). The initial commit and merges
   are refused.
6. **Permissions bootstrap.** If `.selfmcp/permissions.yaml` is missing, a default is written
   (`default: read all, write none`; `AI/` write all; `Inbox/` append; `Private/` hidden).
   An invalid file denies all note access (fail closed). `.selfmcp/` is in `.git/info/exclude`,
   so it is never committed or pushed.
7. **Git isolation.** Every git call ignores system/global config, disables hooks
   (`core.hooksPath=/dev/null`; an empty folder on Windows) and signing, pins the committer to
   `SelfMCP <noreply@selfmcp.invalid>`. Writes are atomic (temp file + rename); a failed
   commit restores the working tree.
8. **Guests and scopes.** `Principal.kind == "guest"` is refused until M7 defines spaces.
   Scope `mcp` = everything (M1); `notes:read` / `notes:write` are honoured already for M2.
9. **Single writer per process.** One `asyncio.Lock`; running several uvicorn workers on the
   same notes dir is not supported in M1.

## Consequences
- The dispatcher must copy `ToolResult.structured["note_commit"]` into `CallOutcome.note_commit`.
- Moving the index update to a procrastinate job later only changes `NotesService._index_changes`.
