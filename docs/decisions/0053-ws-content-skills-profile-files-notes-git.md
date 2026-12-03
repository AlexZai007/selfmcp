# 0053 — WS-Content: skills, profile, files store, notes viewer, owner git remote

Date: 2026-12-04. Status: accepted (done locally, not integrated). Implements the
WS-Skills and WS-Files parts of PLAN M4 (merged into one workstream, WS-Content). Reads
ADR 0003, 0004, 0020, 0049, 0050. Touches ARCH §4.12, §8.1, §8.4, §9.

## Context
ADR 0050 fixed the seams (`contracts.skills`, `contracts.files`, `contracts.notes_git`,
scope `git`, table `file`, `markdown-it-py` + `nh3`). This workstream builds the modules
behind them: `modules/{skills,profile,files,notes_web}` and the skills/profile part of
`mcp_front` (prompts, resources, Skills extension, `get_skill`). It may not edit
`app.py`, the panel, the gateway or contracts.

## Decisions
1. **Slots without editing `app.Services`.** `provide_slot` calls `ctx.provide` when the
   slot exists and otherwise attaches the object under the same name; the front reads
   `skills`, `profile`, `files` with `getattr`. The integrator adds the typed slots.
2. **Skills on disk, one hiding rule.** `<data>/skills/<name>/SKILL.md` (+ files): folder
   name = front matter `name`; invalid skills are left out and reported (`problems()`),
   never break the others; supporting files: no dot names, no symlinks, 256 KiB each.
   `applies_to`/`requires` device names resolve to ids at scan. Every list (prompts,
   `skills/list`, `overview`, instructions) uses `contracts.skills.skill_listed`: only a
   definite `does_not_apply` of an opted-in skill hides; `unknown` never hides; reading by
   name (`get_skill`, `skills/get`, `prompts/get`, `resources/read`) always works and
   `get_skill` puts the core-written applicability line first (ADR 0004 #4). For the
   MCP instructions, the tiering view reads the device like the front (registry, else
   the token snapshot), keys its cache by device too, and lists skills through the profile
   store's `skills_for(device)`.
3. **Three skill surfaces from one builder.** MCP prompts `/self:<name>` (+ `/self:profile`),
   the Skills extension `io.modelcontextprotocol/skills` (SEP-2640: `skills/list`,
   `skills/get`, `skill://<name>/<path>` resources with sha256 + size of the served bytes,
   capability advertised only when the slot is filled), and the service tool `get_skill`.
   A rescan (on access + poll, `SELFMCP_SKILLS_POLL_S`) publishes `prompts_changed`.
4. **Profile.** `<data>/profile/PROFILE.md`; `summary` = `## Summary` or the first
   2,000 chars (instructions, `overview`), `full` = `self://profile` and `/self:profile`.
   `write(text, actor="owner")` keeps one previous version (`PROFILE.prev.md`, never
   deleted by us) and publishes `prompts_changed`. CLI `selfmcp profile show|set`.
5. **Files store.** Blobs `<data>/files/<yyyy>/<id>` + one `file` row (Postgres, memory
   with fakes); signing key `<secrets>/files.key` (32 bytes, 0600, created once). Route
   `GET|HEAD /files/<id>`: one 403 for bad/expired/foreign signatures (checked before any
   lookup), 404 when collected; disposition from the signed URL and the MIME allow-list
   (HTML/SVG/XHTML/JS always `attachment` as `application/octet-stream`), `nosniff`,
   `CSP: default-src 'none'; sandbox`, no referrer. `put` streams with a 100 MiB cap; daily
   `files.gc` job on the worker (server data, ARCH §4.12). `result_ref()` gives the
   gateway `{url, mime, size, name, preview}`.
6. **Git remote = `git http-backend`, responses buffered.** Notes repositories are small,
   so each request is buffered (push ≤ 50 MiB, fetch negotiation ≤ 4 MiB, 2 clone slots,
   300 s timeout). Config only through `GIT_CONFIG_*` (no system/global config): only
   `refs/heads/main` advertised, `updateInstead`, deny deletes and non-fast-forwards,
   `fsckObjects`, `maxInputSize`, `core.hooksPath` = a server-owned folder holding only
   `pre-receive`. Token: scope set exactly `{git}`, Basic password (user ignored) or bearer;
   anything else 401/403 before git runs. Push runs under the notes single-writer lock and
   reindexes when HEAD moved.
7. **Skills and profile need an owner principal with an MCP scope.** A `git` or
   `device:facts` token that reaches `/mcp` gets neither; guests get nothing (M7 surface).
   Two layers: `DeviceAwareVerifier` refuses a token whose scope set is exactly `{git}`
   (401 at `/mcp` and every other owner surface; the git remote alone uses `for_git()`,
   still wrapped by the approvals network watch), and the instructions, `overview` and the
   M2a `get_skill` fallback check `skills_front.allowed(principal)` before reading the
   profile or skill names.
8. **Pre-receive checks every pushed commit**, not only the tip: ref rules, notes path
   validator, protected `.selfmcp/**`, `.git*` and `.gitignore` (it would break the
   server's own `git add`), no symlinks/gitlinks, blob ≤ 5 MiB, push ≤ 50 MiB,
   ≤ 5,000 commits. `.obsidian/` is the one accepted dot folder: stored, never indexed or
   served to tools. Messages name rule + path, never content.
9. **Viewer = panel routes.** `/notes/*` is registered through the panel's `get`/`post`, so
   its session, Origin/`Sec-Fetch-Site`, CSRF and CSP rules apply. The owner sees and edits
   every note (`permissions.yaml` limits AI clients, not the owner; restricted notes are
   marked). Each edit/create/revert is one commit (author `owner via panel`) under the
   notes lock with a stale-edit check (sha256 of the bytes the editor showed). Rendering:
   markdown-it raw HTML off, then `nh3`; links keep http(s), mailto, relative. An edit
   without a version is a conflict (409), never a blind overwrite; creates need none.
10. **Pushed commits are labelled by the server.** A git client writes any author it
   likes, so after a push that moved HEAD (under the lock) the remote appends the new shas
   (`rev-list before..after`) to `<data>/notes-git/pushed-commits`; history and commit
   views show those as `owner via git remote (commit says: <author>)`. Only owner `git`
   tokens can push, so this is about a reliable history, not a privilege boundary.
11. **Files GC deletes rows first.** `index.delete` removes only rows still unsaved and
   returns their ids (`DELETE ... RETURNING`; the memory index matches); only those blobs
   are unlinked, so a file saved while GC runs keeps its row and bytes. Signed URL expiry
   must be 1-12 ASCII digits (`str.isdigit()` let `²` through to a 500).

## Not done (needs shared changes or later milestones)
Modules are not in `DEFAULT_MODULES`; gateway does not yet spill > 200 KB results into the
files store; panel has no nav link to `/notes`, no profile editor and no "what the model
sees" screen; live clients reading prompts/Skills extension unverified (B2); eval profile +
skills scenarios not run (B3); hooks are POSIX only (Windows B7).

## Review fixes (independent critic, 2026-12-04)
Both majors fixed (git-only token at `/mcp`; instructions ignoring hide-when-not-applicable)
and the minors in #9-#11 plus English-only test fixtures. Shared files touched for this
(integrator: keep): `devices/identity.py` (`allow_git`, `for_git`),
`modules/approvals/network.py` (`for_git` keeps the watch), `tiering/view.py` and
`tiering/__init__.py` (principal/device-aware instructions, `devices` getter),
`mcp_front/server.py` (overview and `get_skill` fallback gates). Not WS-Content and left
to their owners: scaffold integration failures (`test_dockerfile_build` x2,
`test_real_packages::test_vendored_pipeline`), mypy in `catalog/effects.py`, and
`gateway/test_sensitive_output_m3::test_catalog_keeps_the_hint_and_never_lowers_it`
(memory catalog store). Default-app wiring stays with the integrator (see Not done); a
smoke test that `create_app()` serves `/notes/`, `/files/` and `/git/notes.git` belongs
with that change.

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/server/tests/{skills,files,notes_web} -q` (after review fixes) | 85 passed |
| `uv run pytest packages -q` (test DB, after review fixes) | 2833 passed, 4 skipped, 1 failed (catalog, not WS-Content) |
| `uv run pytest packages/server -q` (test DB) | 1661 passed, 3 skipped |
| `uv run pytest tests/integration/content -q` (test DB) | 3 passed (Obsidian flow with plain git, applicability, files on Postgres) |
| `uv run ruff check` (own paths) | ok |
