# modules/skills (WS-Skills, M4)

Purpose: the owner's skills `<data>/skills/<name>/SKILL.md` (+ files) on every surface
(ARCH §9, ADR 0004, ADR 0050 #8, ADR 0053): `get_skill`, MCP prompts `/self:<name>`, the
Skills extension `io.modelcontextprotocol/skills` (SEP-2640), `overview` and instructions.

Interface:
- `register(ctx)`: `DiskSkillStore` in slot `skills`, rescan poll (`prompts_changed` on any
  change), CLI `selfmcp skills list|add`. Settings `SELFMCP_SKILLS_{DIR,POLL_S}`.
- `store.py`: front matter `name` (= folder), `description`, optional `trigger`,
  `applies_to`/`requires` (device names resolved to ids at scan), `hide_when_not_applicable`.
  Invalid skills are left out (`problems()`); files: no dot names, no symlinks, 256 KiB each.
- `surfaces.py`: one hiding rule (`contracts.skills.skill_listed`): only a definite
  `does_not_apply` of an opted-in skill hides it from lists; reading by name always works,
  `get_skill` puts the applicability line first. Manifests carry sha256 + size of the bytes
  served on `skill://<name>/<path>`.
- `manage.py` (ADR 0111): `SkillAdmin` for the panel: every folder (valid or not), on/off
  and origin in `.selfmcp/skills.json`, use counts in `.selfmcp/usage.json`, edit/rename,
  files, duplicate, zip import/export, git history + restore, deletes to `.trash/`.
- `front.py`: what `mcp_front` calls (prompts, resources incl. `self://profile`,
  `skills/list`, `skills/get`, overview list); owner principals with an MCP scope only.

Test: `uv run pytest packages/server/tests/skills -q`;
`uv run pytest tests/integration -m "m4 and skills" -q` with the test DB.
