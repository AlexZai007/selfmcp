# 0097 — Notes file manager, folder tools, graph, groups and public links

Date: 2026-12-05. Status: accepted. Touches ARCH §8.3, §8.4, §12.1 (log redaction);
packages `server` (modules `notes`, `notes_web`, `spaces` provenance guard), `core`
(logging); `deploy/Caddyfile.tmpl`.

## Context
Testing the live server, the owner could read, write and delete single notes in the web
viewer (ADR 0095) but could not delete or move a folder, had no file-manager view, no link
graph, and did not see how sharing works. His AI could not remove or move a folder either.

## Decision
1. **Folder tools for AI clients.** `notes_delete` and `notes_move` take
   `recursive: true` for a folder; without it a folder answers `is_folder`. One commit for
   the whole folder, so `notes_revert` restores it. Every note inside needs read + full write
   for the caller; a folder that is append-only or holds an append-only rule is refused
   (`append_only`); a hidden folder looks missing; hidden names or links inside refuse
   (`unsupported_content`); at most 5000 files. An empty folder is removed without a commit.
   `NotesGuard` carries guest provenance marks of every moved note.
2. **File manager in `/notes/`** (the Notes nav entry is unchanged). Tree with checkboxes:
   delete or move several items as one commit; drag and drop onto a folder row or a path
   crumb (`notes.js` only fills the page's own forms, so everything also works without
   script); new folder (on disk only until it holds a note: git keeps no empty folders);
   item page with rename, move, delete, groups and public link; search over names and text;
   recent changes with a Revert per commit. The owner is not bound by AI-client write rules,
   but **append-only folders never lose notes, even from the panel**: deletes and moves away
   are refused for them (and for folders holding one); moving into them is allowed. Panel
   moves carry guest provenance marks too (M7, G18).
3. **Graph** `/notes/graph` + `/notes/graph.json`: notes as nodes, `[[wikilinks]]` (full path
   or note name, shortest path wins, like Obsidian) and relative Markdown links as edges,
   none from fenced code; filter by folder or space; at most 1500 nodes. Drawn by a
   self-hosted ~150-line `graph.js` (SVG, simple force layout), no library, no CDN; the
   panel CSP is unchanged.
4. **Groups = spaces (M7).** Each row and item page shows the spaces whose notes items cover
   it (directly or through a folder); add to / remove from a space, or create a space with it
   and go to its Share page, where the existing guest-link flow makes the link for another
   person's AI. No new sharing mechanism.
5. **Public links** `/p/<token>[/<path>]`, read-only, no sign-in. Off until the owner makes
   one from an item page: a required "I understand" box plus a confirm dialog (no passkey:
   it grants read of chosen notes only, revocable at once). Optional expiry 1–365 days,
   revoke on `/notes/public` (all links, with state). Token: 256-bit, only its SHA-256
   stored, in `<data>/notes-public/links.json` (0600, a JSON file rather than a migration so
   it needs no schema change; an unreadable file means no link works), registered with the
   log scrubber, and `/p/<segment>` is redacted like `/s/` in the app log formatter and
   both Caddy log filters. Pages: own CSP (`default-src 'none'; style-src 'self';
   img-src 'none'`, no script), `X-Robots-Tag: noindex`, `no-referrer`, `no-store`; Markdown
   through the same sanitizer, images dropped. A folder link serves only text notes inside
   that folder (validated, canonical path, no traversal) and never a note whose
   `permissions.yaml` read is `none` (checked on every request; such notes cannot be made
   public at all). Links to notes outside the share render as plain text; "linked from"
   lists shared notes only. Unknown, expired and revoked tokens get one 404 page; more than
   10 unknown tokens a minute from one address answer 429.
6. Every screen explains itself in `notes_web/strings/en.toml` (`notes_web.help.*`).

## Why
- Reusing notes permissions and one-commit-per-action keeps every new action undoable and
  inside the rules AI clients already follow.
- Spaces already carry guest links, quotas and revoke; a second sharing model for people
  would split the owner's picture of who can read what.
- A file store for public links avoids a migration while another workstream changes the
  schema, and it fails closed.

## Tests
`tests/notes/test_folders.py`, `tests/notes_web/test_manager.py` (manager, groups, graph
data, public links incl. traversal, hidden notes, expiry, revoke, guessing, log redaction),
`tests/notes_web/test_public_units.py`, `tests/notes_web/test_manager_browser.py` (Chromium
under the CSP: select-all, drag and drop, delete + revert, graph click, public page),
`tests/spaces/test_notes_guard.py` (folder move keeps marks), installer Caddyfile render.

## Results (2026-12-05, local)
`make ci-local`: lint, mypy, licences, static, db check green; unit Linux 4465 passed /
31 skipped; integration 115 passed / 12 skipped; native 4474 passed with one flake in
`bridge/test_concurrent_calls_do_not_cross` (connection refused under load, untouched
here), native re-run 4475 passed / 21 skipped. gitleaks over the tree: no leaks outside
pytest caches. Windows not run (B1/B7).
