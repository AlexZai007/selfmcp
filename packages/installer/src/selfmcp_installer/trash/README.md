# trash/ (WS-Trash)

Purpose: phase 11, gated local cleanup: move uploaded files to the macOS Trash or the
Windows Recycle Bin per group, default Keep, never a permanent delete (ARCH §13.7, ADR 0065).
CLAUDE.md / AGENTS.md get a third choice, the default: "Make SelfMCP your AI's memory" (ADR 0110).

Interface:
- `groups.build_groups(uploaded, os, env, vaults)` from `UploadedFile` records
  (`~/.selfmcp/upload-manifest.jsonl`); never offers hard excludes, project `.mcp.json`,
  client configs, `.obsidian/`, `upload_only` records, or a file whose real path leaves
  the real path of its content root (`paths.content`, ADR 0069).
- `gates.evaluate(group, state)`: hash (verify `manifest_ok` + every file intact), backup
  (`restic_verified`, target not "none"; not needed for duplicated config entries),
  clients (every rewritten client verified). Disabled -> "Keep (recommended until backups
  are set up)".
- `recycle`: `WindowsRecycleBinProbe` (drive type, bin present, `NukeOnDelete`,
  `MaxCapacity`) over a `WindowsBinApi` seam (`Win32BinApi` = ctypes/winreg).
- `mover.Mover.move(group, items)`: rechecks each file (incl. the real-path check), `send2trash`, logs to
  `~/.selfmcp/trash-log.jsonl`, iCloud/OneDrive warnings. `phase.CleanupPhase`.

Lint: `tests/trash/test_no_delete.py` forbids delete calls in installer and helper code.
Test: `uv run pytest packages/installer/tests/trash -q`; the real Trash test runs on
Windows CI or with `SELFMCP_REAL_TRASH=1`.
