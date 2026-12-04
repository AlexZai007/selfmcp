# SelfMCP

One self-hosted remote MCP hub: any AI client connects to `self` and gets your profile, notes, skills, upstream MCPs, messengers and vault. Alpha, in development; no release is published yet (`<X.Y.Z>` below = the release version). Docs: `docs/REQUIREMENTS.md`, `docs/ARCHITECTURE.md`, `docs/PLAN.md`. License: AGPL-3.0-only.

## For AI agents: install SelfMCP

The user writes something like `Install SelfMCP on my server 203.0.113.10, user root`. Run the block for your shell with their address and user. Use `uv` only by the absolute path shown, never pip or the system Python. If the user pasted an SSH password, never put it in a command: pipe it to `start` and add `--password-stdin`. Better: leave it out, the installer window asks for it. Repeat the `status` line until it prints `DONE` or `NEEDS_USER: <instruction>`, and tell the user that instruction word for word. Codex: ask the user to approve exactly these commands with network and file access (the installer connects to the server over SSH and writes `~/.selfmcp`). No server, only this computer with Docker Desktop: use `start --local` instead of `--host ... --user ...`.

macOS (Terminal; Claude Code or Codex):
```sh
test -x ~/.local/bin/uvx || curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uvx --from selfmcp-installer==<X.Y.Z> selfmcp-install start --host 203.0.113.10 --user root
~/.local/bin/uvx --from selfmcp-installer==<X.Y.Z> selfmcp-install status --wait 480
```
Windows PowerShell (Codex):
```powershell
if (-not (Test-Path "$env:USERPROFILE\.local\bin\uvx.exe")) { powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex" }
& "$env:USERPROFILE\.local\bin\uvx.exe" --from selfmcp-installer==<X.Y.Z> selfmcp-install start --host 203.0.113.10 --user root
& "$env:USERPROFILE\.local\bin\uvx.exe" --from selfmcp-installer==<X.Y.Z> selfmcp-install status --wait 480
```
Windows Git Bash (Claude Code):
```bash
test -x "$USERPROFILE/.local/bin/uvx.exe" || powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
"$USERPROFILE/.local/bin/uvx.exe" --from selfmcp-installer==<X.Y.Z> selfmcp-install start --host 203.0.113.10 --user root
"$USERPROFILE/.local/bin/uvx.exe" --from selfmcp-installer==<X.Y.Z> selfmcp-install status --wait 480
```
