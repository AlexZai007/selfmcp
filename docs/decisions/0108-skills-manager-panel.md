# 0108 — Skills screen as a manager: edit, on/off, history, trash, import/export

Date: 2026-12-06. Status: accepted. Touches ARCH §9; `modules/skills` (`store`,
`surfaces`, new `manage`), `panel` (`routes/skills`, `core`, templates `skills`, `skill*`,
`_skill_help`, `panel.css`, `panel.js`, `strings/en.toml`). Reads ADR 0053, 0099.

## Context
After the first real install (21 skills migrated from `~/.claude/skills`) the owner said
the Skills screen was unusable: it was a read-only list; editing meant SSH. Skills had
no history, so an overwrite could not be undone (setup_api leaves owner-edited skills
alone for that reason), and migrated folders with names like `My_Skill` were silently
left out.

## Decisions
1. **One list of every skill folder**, valid or not: description (front matter), where it
   came from, files + size, last change, on/off, how often AI opened it, search and
   All/On/Off/Needs fixing filters. Invalid ones say why in plain words and how to fix.
2. **On/off without touching SKILL.md.** `<skills>/.selfmcp/skills.json` keeps the
   switched-off names and each skill's origin (panel, import, copy, restore; none =
   "copied from your computer"). The store keeps off skills out of every client surface
   (lists, `get_skill`, prompts, extension, resources) and shows them to the owner only
   (`owner_view`, `disabled`). The state file is part of the rescan signature.
3. **Per-skill use count** in `.selfmcp/usage.json`, bumped when a client opens a skill
   (`get_skill`, `prompts/get`, `skills/get`, `resources/read` of SKILL.md). The call log
   never stores arguments, so it cannot give this.
4. **History = git in the skills folder** (same CLI wrapper as notes, hooks off). The
   first use commits what is there; changes from elsewhere (installer, CLI) get their
   own "Changes made outside the panel" commit before each panel change. Restore a
   version = check out the skill folder at that commit and commit again. Without git the
   screen still works; History says it is off.
5. **Deletes are recoverable**: a deleted skill or file moves to `<skills>/.trash/<id>/`
   (also committed as a deletion) and "Recently deleted" restores it (a taken name gets
   `-2`). Nothing is erased from the panel; `.trash` and `.selfmcp` are git-excluded and
   never served (dot folders).
6. **Editor**: SKILL.md as fields (name = rename, description with "tells the AI when to
   use it", instructions with server-rendered Preview through the notes sanitizer, other
   front matter as YAML). Only-body edits keep the front matter text as written. A plain
   file mode fixes unreadable headers; an invalid save never reaches the disk and the
   page keeps the owner's text. An invalid folder name is normalized on save. Other files
   are edited as text; add / rename / delete. Unsaved-changes guard and Ctrl/Cmd+S.
7. **Import / export**: zip (several skills per zip), folder upload, or pasted SKILL.md;
   names made valid, a taken name is skipped with the reason; uploads up to 12 MB
   (`Panel.post(max_bytes=...)`). Export = zip of the folder. Duplicate = `<name>-copy`.
8. Panel URLs: `/panel/skills/<name>` for a skill; actions that are not skills use a `+`
   prefix (`+new`, `+import`, `+preview`, `+trash/<id>/restore`), which no skill name can
   contain. Delete has its own confirm page; no passkey (it is undoable).

## Why
Plain words and undo everywhere make the screen safe for a non-technical owner; keeping
state next to the skills (not in Postgres) keeps skills a portable folder and backups
unchanged (the `skills` backup source already copies the whole folder).
