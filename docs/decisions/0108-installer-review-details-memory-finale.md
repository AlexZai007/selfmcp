# 0108 — Installer screens: full details, sign-in confirmation, "SelfMCP as memory", the ending

Date: 2026-12-06. Status: accepted. Touches ARCH §13.3, §13.6, §13.7, §13.8; package
`installer` (`contracts/ui`, `scan`, `filter/phase`, `migrate/placement`, new
`migrate/describe`, `clients/rewrite`, new `clients/instructions`, `trash/phase`,
`summary`, new `wizard/views`). Refines ADR 0103 (short review) and ADR 0085 (placement).

## Context
After the first real install the owner liked the short, browser-only wizard, but could
not see which files and secrets would move, could not change single items, found the
placement and sign-in steps unclear, and wanted the AI to use SelfMCP as its memory and
a real ending screen.

## Decisions
1. **Summary on top, everything under "Show details".** Forms stay data. New optional
   presentation fields: `FormField.view` (`tree`, `status`, `bars`, `preview`, `pick`,
   `file`), `FormField.group` (fields with one group fold into one closed `<details>`),
   `FormField.items` (read-only lines), `Choice.parent` and `Choice.weight` (tree and
   sizes). `wizard/views.py` draws them; still no script (CSP), widths by classes.
2. **Scan: a file tree.** Every file that moves, by folder, with counts, sizes and a box
   per folder and per file (all ticked). Unticked paths go to `ScanOptions.skip`
   (`scan-choices.json`); the scanner reports them as `excluded` (`owner_skipped`) and
   never reads, uploads or trashes them. Any change gets a "Check your choice" screen.
3. **Filter: every item.** Type, file, line, masked length (never the value), and
   Vault / Keep / Skip file, starting at the suggestion. Above 1000 random-looking strings
   those are one line per file. "Skip file" adds the file to `ScanOptions.skip` and drops
   it from the plan. A changed review gets a check screen with the exact result.
4. **Placement rows** say what each MCP does (catalog text, known names, then kind), the
   suggestion and why.
5. **Sign-in needs an explicit answer**: "I signed in" or "Skip for now" (with the exact
   later command); the screen shows every app's status. `codex`/`opencode` CLI logins run
   in a thread beside the screen (they froze the window).
6. **"Make SelfMCP your AI's memory" (default for CLAUDE.md / AGENTS.md).** The file,
   already uploaded and unchanged, is backed up to `~/.selfmcp/backups/instructions-*`
   and rewritten to one marked block (`selfmcp:begin` / `selfmcp:end`): use `self` as
   memory, read the profile and old instructions there, write new facts there, call
   `search_tools` before "I can't". `rollback-clients` restores it unless edited since.
7. **The last screen**: one link, key numbers, prompts to try, calm "when you have a
   minute" list (MCPs to finish, apps to sign in later, no backup), how to undo, the full
   report folded. No copy button: the page has no script; the link selects on click.

## Why
Defaults stay one click; every choice is visible and overridable (Principle #1: simple
default, control as an option). Skips reuse the scan options, so filter, upload and
cleanup agree without new plumbing.
