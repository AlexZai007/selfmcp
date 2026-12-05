# 0094 — Installer dry run: report only, counts not values

Date: 2026-12-05. Status: accepted (done locally). Touches ARCH §13.1 (CLI), §13.5,
§13.6; package `installer` (`dryrun/`, `cli.py`). Adds `docs/LOCAL-QUICKSTART.md`.

## Context
Before the owner installs on his real laptop he needs to see what the installer would
find and decide: how many notes, skills and MCP entries, which MCPs stay local, how many
values would go to the vault. The only way to see that was a real `start`, which uploads
and rewrites clients.

## Decision
1. `selfmcp-install dry-run --out <file>`: scan (phase 6), filter (phase 7) with the
   default choices, the redaction build in memory (distinct vault values per file) and
   `plan_migration` with inference's placement suggestion (phase 8 form defaults).
2. Report only: no daemon, no state, no `~/.selfmcp`, no server, no Trash, no client
   rewrite. OCR is not installed (images get the non-OCR checks; the report says so).
3. The Markdown report holds counts, vault and MCP names, suggested keep-or-move with the
   placement reason and per-file **counts** of values; never a value or note text.
   `check_no_values` refuses a report containing any MCP value bound for the vault, and
   the output path is written only if new or an earlier dry-run report.

## Why
- A separate command keeps `start` unchanged and cannot reach an upload by mistake.
- Counts per file are enough to review where secrets sit without copying them anywhere.

## First run on the owner's laptop (macOS, 2026-12-05)
Ran in about 70 s. Two findings for later work (not changed here):
- `~/.claude.json` is a filter input as an MCP config file; it also holds Claude Code's
  per-project state, so it produced most detections (thousands of entropy-only hits and
  hundreds of "confirmed" ones). The review form would list them all. Narrowing the
  filter to the MCP entries of that file is an open item.
- Entropy-only (review) hits dominate overall; the review form needs grouping per file.

Both are settled by ADR 0103 (client configs no filter input, review grouped by file,
memory off by default, cloud placeholders downloaded first or skipped). Second run the
same day: 5502 -> 729 detections, 346 -> 77 values to the vault, 5156 -> 652 for review.

## Tests
`packages/installer/tests/dryrun` (both synthetic homes): every group present, no planted
or bait value in the report, the value gate fires, an unrelated file is never
overwritten, the CLI changes nothing in the scanned home.
