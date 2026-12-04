# 0069 — WS-InstallerSafety: links out of content roots, Wi-Fi/PIN labels, several config paths

Date: 2026-12-04. Status: accepted; integrated by [ADR 0068](0068-m5-finish-integration.md).
Touches ARCH
§13.6, §13.7, §13.8. Follows the review of [ADR 0067](0067-m5-integration.md).

## Context
- **Major.** `trash.groups.group_of` and `trash.mover` judged a path by its name only. A
  skill folder that is a symlink (`~/.claude/skills/x -> ~/dotfiles/x`) gave paths that
  read `~/.claude/skills/x/SKILL.md` but open, and on cleanup *move*, the file in the
  dotfiles checkout. The mover's `is_symlink()` sees only the last component. The
  scanner walked the link target (its walk is rooted at the real path of the skill
  folder), so those files were uploaded too, with nothing marking them as different.
- **Minor.** The filter did not know `WiFi:`, `PIN:` / `PIN code:` (4-digit values fell
  under the 6-character password floor) and highlighted nothing for a short random token
  after a plain `label:` (the entropy pass needs 20+ characters).
- **Minor.** `ClientRewrite.config_path` held one path; Claude Desktop on Windows has a
  classic and an MSIX config.

## Decisions
1. **One content-root rule** (`installer/paths/content.py`). `content_root(path)` gives
   `(group, title, root)`: vault root, `~/.claude` (CLAUDE.md), `~/.claude/skills|agents|
   commands`, `~/.claude/projects` (memory; root is `projects/`, so a memory folder
   linked out is treated like a skill folder linked out), Codex home / `skills`.
   `outside_reason(path, root)` resolves every link and junction on **both** sides and
   refuses: real file not under the real root; real file a hard exclude (env as written
   and resolved); real file under `~/.claude/projects` without `memory` as its second
   part. A whole root that is itself a link (dotfiles `~/.claude/skills`) still counts.
2. **Cleanup.** `group_of` = name rules + `contained`; `build_groups` skips
   `upload_only` records and stores each item's `root`. `Mover._refusal` re-derives the
   root (`Mover.vaults`, set by the phase from the same vault list; falls back to the
   item's root only when the path is under it) and applies `outside_reason` right before
   the move. Refusals are plain lines ("a link to a file outside its content folder").
3. **Scan + upload.** The scanner flags a skill folder or content file whose real path
   leaves its content root `payload.upload_only` (also in `Finding.public()`) with a
   warning line. Such content is uploaded like the rest (it is the owner's skill) and
   recorded `upload_only` in `upload-manifest.jsonl`; phase 9 keeps the flag
   (`dataclasses.replace`). Vault walks were already contained (ADR 0062).
4. **Filter.** Password names add `passcode`, `pin` / `pin code` / `пин-код` as whole
   words (`spin`, `Pinterest` no longer match), `wifi` / `wi-fi` / `вайфай` as the last
   word (`wifi_ssid`, `WiFi network` do not), `wlan` (a bare network label is
   report-only, see 6). A PIN-type label accepts a 4-5
   character value (not all one character). After a plain `label:` with no secret word,
   a single 6-19 character token mixing three of lower/upper/digit/symbol, not a
   date, version, path, URL, e-mail, tag or phone, becomes a **report-only**
   `high_entropy` hit (O20): shown in the review, moved only if ticked.
5. **`ClientRewrite.config_paths`** (tuple, local, dropped from the server copy and
   restored by `merge_server_copy`). `config_path` stays as the first entry; a
   before-validator keeps the two consistent, so older state files load unchanged (no
   schema bump). The rewrite records every config file; rollback keeps the list and
   removes `self` from each file that has it.

6. **Review fixes.**
   - Single-file roots: `content_root` gives `CLAUDE.md` / `AGENTS.md` the file itself as
     root; `outside_reason` resolves only its folder, so the link must point at the very
     file named so (`CLAUDE.md -> settings.json` is refused).
   - Real-path name rules: `NEVER_NAMES` (moved to `paths.content`), hard excludes and
     `.obsidian` (relative to the real root) are checked on the real file. A link to a
     config, an exclude or Obsidian settings is not uploaded at all (scanner warning);
     only "outside its content folder" stays upload-only. The vault walk also skips a
     file whose real path sits in a hidden folder (a harmless-named link to `.obsidian`).
   - Mover: the root is always derived again from the path; no root, or an item whose
     stored root differs, is refused (a forged `root="/"` cannot widen it). `under()`
     never matches an empty or drive-only root, and compares case-sensitively when the
     real root's volume is case-sensitive (probe: the case-swapped path is the same file).
   - Filter: a bare `Wi-Fi:` / `WLAN:` / `Вайфай:` label usually holds the network name;
     its value is highlighted only (report-only) and only when it is one token that looks
     like a key. `Wi-Fi password:` stays a validator hit. Network names are negatives in
     the fixture gate. Short-mixed hits on SKU/room codes are accepted (report-only).

## Why
One function decides "inside" for the scanner, the groups and the mover, so the three
cannot drift. Uploading linked content keeps the owner's skills; refusing to trash it
keeps an outside folder (a git checkout shared by other tools) untouched.

## Tests
`tests/trash/test_link_escape.py` (both fixtures: linked skill folder upload-only and
refused by groups and a forced mover call, linked agents subfolder, whole root linked,
projects outside memory by real path, memory folder linked out, no root, CLAUDE.md
linked to settings.json or to another file, a folder link into `.obsidian`, a forged
broad root, `under()` on empty roots and case);
`tests/flow/test_whole_install.py::test_whole_install_with_a_symlinked_skill_folder`
(whole daemon flow, verified backup, "trash" on every screen: linked files uploaded only
as `upload_only`, nothing else from outside the home uploaded, nothing outside the home
trashed, the dotfiles folder byte-identical); filter label and short-token tests;
`ClientRewrite` paths in `tests/contracts` and `tests/clients`.
