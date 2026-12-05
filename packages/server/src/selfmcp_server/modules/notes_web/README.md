# modules/notes_web (WS-Files, M4; file manager ADR 0097)

Purpose: notes web viewer and file manager `/notes/*`, public note links `/p/*` and owner
git remote `/git/notes.git` (ARCH §8.1, §8.4; ADR 0050 #10, 0053, 0097). Register after
`modules.notes` and `panel`.

Interface:
- Viewer (`viewer.py`, `owner_ops.py`): rendered Markdown (`render.py`: markdown-it raw HTML
  off, then nh3), backlinks, history + diff, revert, editor with a stale-edit check. Owner
  panel session, panel CSRF/Origin checks and CSP; every change one commit `owner via panel`.
- File manager (`manager.py`, `static/notes.js`): tree with multi-select delete/move, drag
  and drop, folders, item page (rename, move, delete, groups = M7 spaces, public link),
  search, recent changes with revert, graph (`graph.py`, canvas `static/graph.js` with file tree and `/notes/peek/<path>` side panel, ADR 0099). Append-only
  folders refuse deletes and moves away. Strings and screen help in `strings/en.toml`.
- Public links (`public.py`, `public_pages.py`): token hash only in
  `<data>/notes-public/links.json`; own CSP (no script, no images), `noindex`.
- Git remote (`git_remote.py`): `git http-backend` smart HTTP, token scope `git`, push under
  the notes lock, `pre-receive` checks (`prereceive.py`, `hook.py`), push log labels.
- CLI `selfmcp notes-git token`. Settings `SELFMCP_NOTES_WEB_{VIEWER,GIT_REMOTE,
  GIT_TIMEOUT_S,PUBLIC_LINKS}`. Needs the `git` CLI.

Test: `uv run pytest packages/server/tests/notes_web -q` (browser test needs
`make playwright-install`; `SELFMCP_PANEL_SHOTS=<dir>` keeps screenshots);
`uv run pytest tests/integration -m "m4 and files" -q` with the test DB.
