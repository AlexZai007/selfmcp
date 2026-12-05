# installer/dryrun

Purpose: `selfmcp-install dry-run --out <file>` (ADR 0094): run phases 6-8's decisions
(scan, secret filter, MCP inference and keep-or-move suggestion) on this computer and
write a Markdown report of counts, names and suggested choices. Report only.

Rules: no upload, no server, no installer state (`~/.selfmcp` untouched), no Trash, no
client rewrite, no OCR install (images get the non-OCR checks). The report never holds a
secret value or note text: per file only "how many values would move to the vault";
`check_no_values` refuses a report that contains any MCP value bound for the vault. The
output file is written only if it is new or an earlier dry-run report.

Scans with the install's defaults (memory off; `--include-memory` counts it, ADR 0103).
Interface: `dry_run(os, env, catalog=, reader=, options=) -> DryRun`, `render(DryRun) -> str`,
`write_report(path, text)`; CLI `selfmcp_installer.cli:dry_run`.

Test: `uv run pytest packages/installer/tests/dryrun -q` (macOS and Windows synthetic
homes: counts, no planted value in the report, nothing written outside `--out`).
