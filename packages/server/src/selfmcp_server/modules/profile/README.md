# modules/profile (WS-Skills, M4)

Purpose: the owner profile `<data>/profile/PROFILE.md` (ARCH §9, ADR 0050 #8, ADR 0053).

Interface:
- `register(ctx)` (after `modules.skills`): `DiskProfileStore` in slot `profile`
  (`contracts.skills.ProfileStore`, also the M1 `ProfileSource`): `summary(max)` = the
  `## Summary` section or the first 2,000 chars (instructions, `overview`); `full()` =
  resource `self://profile` and prompt `/self:profile`; `skills()` from the skill store;
  `skill_spec(name)` for `get_skill`; `write(text, actor="owner")` keeps one previous
  version as `PROFILE.prev.md` and publishes `prompts_changed`.
- CLI `selfmcp profile show [--summary] | set <file>` (e.g. a `CLAUDE.md`).
- Settings `SELFMCP_PROFILE_PATH`.

Test: `uv run pytest packages/server/tests/skills -q -k profile` (+ front tests there).
