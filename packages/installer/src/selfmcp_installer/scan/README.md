# installer/scan

Purpose: phase 6 (ARCH §13.5). Finds Obsidian vaults (registry first, iCloud folder,
"find more vaults"), Claude Code content (CLAUDE.md, skills, agents, commands, memory),
Codex AGENTS.md/skills and MCP entries of Claude Code (user + project scope), Claude
Desktop (classic + MSIX), Cursor, Codex and OpenCode. Emits `Finding`s (contracts).
Choices (ADR 0103, `options.py`, `~/.selfmcp/scan-choices.json`): memory off by default;
cloud placeholders downloaded first (`cloud.hydrate`, bounded) or skipped; `skip` = paths
the owner unticked in the file tree (`tree.py`, ADR 0110), reported `excluded` and never read.

Rules: hard excludes (transcripts `.jsonl`, Codex sessions/history, `~/.selfmcp`) are
reported as `excluded` and never opened; a project `.mcp.json` is read for names only
(`project_mcp_config`, read-only, O22); `PermissionError` = `permission_denied` with a
fix + Rescan (O7); client configs are no filter input; links are
followed only inside the folder being walked (no loops), excludes checked on the real
target too; nested vaults are walked once; content behind a link out of its content
root (a symlinked skill folder) gets `payload.upload_only` (ADR 0069). Content findings
carry `payload.rel` (`vaults/<name>/..`, `home/..`, `codex/..`, `appdata/..`), the same
on both OSes, used by the filter and the redaction map.

Interface: `scan(os, env, reader=HostReader(...)) -> ScanResult` (`.findings`,
`.counts()`, `.summary()`, `.public_lines()`, `.text_inputs()`, `.images()`, `.apps()`),
`find_vaults(roots)`, `HostReader` (read-only disk access; test hooks `denied`,
`placeholder`), `ScanPhase(env, selfmcp_dir)` (writes `~/.selfmcp/findings.jsonl`).
MCP entries go to `contracts.infer_entry` (WS-Migrate unwraps `cmd /c`).

Test: `uv run pytest packages/installer/tests/scan -q` (both OS fixtures on any host).
