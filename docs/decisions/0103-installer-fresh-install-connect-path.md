# 0103 — Installer for a real fresh install: connect path, OpenCode, full backups, summary

Date: 2026-12-05. Status: accepted. Touches REQUIREMENTS principle #1 and the installer
section, ARCH §13.3, §13.5, §13.7, §13.8; packages `installer` (`cli`, `daemon`,
`provision/archives`, `scan/options`, `scan/cloud`, `scan/scanner`, `filter/phase`,
`migrate/upload`, `migrate/ledger`, `migrate/plan`, `clients/*`, `summary`, `wizard`,
`dryrun`), `server` (`setup_api` `POST /connect`). Answers the three open questions of
ADR 0094.

## Context
The owner reinstalls his test server from his laptop in Cloud mode: four iCloud Obsidian
vaults, CLAUDE.md, skills, twelve MCP entries (seven for the server, four local-only, one
project-scoped), an OpenCode config, Telegram. Walking that path on the fake VPS and a
report-only dry run of the laptop showed: no way to install from a checkout (images had
to be pulled), `resume` lost `start`'s options, `~/.claude.json` fed ~230 fake secrets and
~4500 review lines into the filter, 35 stale memory files would move, 52 iCloud files were
placeholders, MCP drafts waited for a manual review (unlike a pasted config, principle #1),
OpenCode was not read, and rollback could not read values the server binds to an MCP.

## Decision
1. **From a checkout**: `make vps-install VPS_HOST=<ip>` builds the images for the
   server's CPU, saves them as archives and starts the installer with
   `--provision-settings build/fresh-install/provision.yaml` (archives, the connector
   profile, memory limits). `start` saves its options to `~/.selfmcp/launch.json`;
   `resume` reuses them.
2. **What is scanned** (ADR 0094 questions): client configs are read for their MCP
   entries only, never as filter input (their values move with the MCP, item 4);
   Claude Code memory files are **off by default** (`excluded`, reason
   `claude_memory_off`), one toggle after the scan turns them on; cloud placeholders are
   reported with a choice "download first" (default; `brctl download` on macOS,
   `attrib +P` on Windows, 20 s per command, 5 min in all, never hanging) or "skip". The
   choices live in `~/.selfmcp/scan-choices.json` so filter, upload and resume scan the
   same files. `dry-run --include-memory` counts memory too.
3. **Review is one screen**: counts per file, "accept every suggestion" by default; the
   detailed list groups by file (values the filter is sure about) and shows the 25 files
   with the most random-looking strings, the rest as one line.
4. **Connect path**: each MCP that moves is sent as its client entry to
   `POST /setup/api/connect`, which runs the pasted-config path (ADR 0096, ADR 0100):
   header and env values go to the vault bound to that MCP, config files named in args
   or env (64 KB, config-like extensions) are sent and mounted, packages get public
   network, and it is installed now (an existing one is updated in place). The ledger
   records the answer per MCP (status, namespace, link; no values). Whatever the server
   cannot take (no connector runtime, refused, no answer) **stays in the client**; a
   resume sends it again. A server without the route still gets drafts.
5. **OpenCode** (`~/.config/opencode/opencode.json`, key `mcp`, local `command` lists and
   `environment`, remote `headers`) is a client like the others: scanned, migrated,
   `self` added as a remote entry, login via `opencode mcp auth self`, rollback.
6. **Safety**: before a client config changes, next to the redacted backup the installer
   keeps a **full copy** (`*.full.json` entries as they were, `*.orig` the file's bytes,
   owner-only). Rollback uses it when a vault value cannot be read. An older `self`
   (a previous server) is replaced only after a question (default: replace) and comes
   back on rollback. Local deletion stays Trash-only; transcripts are never read.
7. **Summary**: the install ends on a page (also `~/.selfmcp/summary.md`): what moved,
   what stayed and why, where the backups are, how to undo (`rollback-clients`, or copy
   an `*.orig` file back).
8. The wizard uses the panel's colour tokens and type (ADR 0099).

## Why
Principle #1: an MCP moved by the installer must behave like one the owner pasted, with
nothing left to approve by hand. Values stay local only where they already were (the
full copy sits beside the config that held them, owner-only), and every change keeps an
exact way back.

## Consequences
- `~/.selfmcp/backups/<ts>/` now holds secrets (the same ones the configs held). The
  summary names the folder; the owner deletes it once satisfied.
- The redacted backup remains for installs made before this ADR.
- A server without the connector runtime keeps package-based MCPs in the clients and
  says so in the summary and the last wizard screen.
