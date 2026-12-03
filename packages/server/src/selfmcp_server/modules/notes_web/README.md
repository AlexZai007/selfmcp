# modules/notes_web (WS-Files, M4)

Purpose: notes web viewer `/notes/*` and owner git remote `/git/notes.git` (ARCH §8.1,
§8.4; ADR 0050 #10, ADR 0053). Register after `modules.notes` and `panel`.

Interface:
- Viewer (`viewer.py`, `owner_ops.py`): tree, rendered Markdown (`render.py`:
  markdown-it raw HTML off, then nh3), front matter apart, backlinks, history + diff,
  revert, textarea editor with a stale-edit check; one commit per change, author
  `owner via panel`. Owner panel session, panel CSRF/Origin checks and CSP. The owner sees
  every note; ones AI clients cannot read are marked. Strings in `strings/en.toml`.
- Git remote (`git_remote.py`): `git http-backend` smart HTTP; token with scope exactly
  `git` as Basic password or bearer; only `main` advertised; push under the notes lock,
  `updateInstead`, then reindex; pushed shas go to `push_log.py` and history labels them
  `owner via git remote` (never the client-written author). `pre-receive` (`prereceive.py`, run by `hook.py`) checks
  every pushed commit: ref, fast-forward, path validator, protected paths, `.obsidian/`
  allowed, no symlinks/gitlinks, blob 5 MiB, push 50 MiB.
- CLI `selfmcp notes-git token [--expires --token-file]`. Settings
  `SELFMCP_NOTES_WEB_{VIEWER,GIT_REMOTE,GIT_TIMEOUT_S}`. Needs the `git` CLI.

Test: `uv run pytest packages/server/tests/notes_web -q` (plain `git clone/push`);
`uv run pytest tests/integration -m "m4 and files" -q` with the test DB.
