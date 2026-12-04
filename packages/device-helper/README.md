# selfmcp-device-helper

Purpose: report this computer's device facts (OS, OS version, shell, installed apps,
local-only MCP names) to the SelfMCP server at AI-client session start (ARCH §5.5).
One script, standard library only, no daemon; never prints to stdout (a Claude Code
`SessionStart` hook's stdout becomes model context) and always exits 0.

Install: the installer (`selfmcp_installer.device.helper_install`, phase 10) copies
`helper.py` to `~/.selfmcp/device-helper/`, writes `config.json` and an owner-only `token`
(scope exactly `device:facts`, bound to this device, issued only with an owner session,
ADR 0020 #30), and adds a `SessionStart` hook to `~/.claude/settings.json`. Codex: no
equivalent hook yet (blocked on B3).

Interface: `helper.py report [--force]` (throttled to once per 6 h), `helper.py facts`
(prints what would be sent). `POST /api/device/facts` with `{"device_id", "facts"}`.

Test: `uv run pytest packages/device-helper -q`.
