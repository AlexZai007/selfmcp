<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="SelfMCP" src="docs/assets/logo-light.svg" width="300">
  </picture>
</p>

<p align="center">
  <b>One MCP for every AI you use.</b><br>
  A self-hosted hub: connect Claude Code, claude.ai or Codex to <code>self</code> once and get your
  profile, notes, skills, all your MCP servers, a password vault and messengers behind it.
</p>

<p align="center">
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Status: alpha" src="https://img.shields.io/badge/status-alpha-orange">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776ab">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-remote%20server-1c1c1e">
</p>

<p align="center">
  <img alt="Paste an MCP command, approve it, and it is on every client" src="docs/assets/demo-add-mcp.gif" width="900">
  <br><sub>Paste the same <code>claude mcp add …</code> line you would put in a local config, approve it, done: every AI client
  connected to <code>self</code> can use it, without reconnecting. (<a href="docs/assets/demo-add-mcp.mp4">MP4</a>)</sub>
</p>

> [!WARNING]
> **Alpha, not released yet.** Milestones M1-M7 are built and pass their tests locally; CI has
> not run on GitHub yet, real Claude Code / claude.ai / Codex sessions are still being verified,
> and no package is published. Do not put data you cannot lose into it yet. Status:
> [docs/PLAN.md](docs/PLAN.md).

## Why

Every AI client keeps its own config: MCP servers, keys, instructions, memory. Switch from Claude
Code to Codex, open claude.ai on the phone, set up a new laptop, and you start over.

SelfMCP moves all of that to one server you own. Clients only know one MCP, `self`.

The rule the project is built on: **using AI through `self` must feel no different from using
local MCPs, or like magic.** You install it and only gain things (shared memory, shared projects,
MCPs moved to the server) without new steps:

- anything you would write into a local client config works by pasting the same thing into
  SelfMCP (or by your AI passing it along);
- there are no dead ends, and every error says what to do next;
- when safety and simplicity conflict, the simple option is the default and the safe one is a
  setting.

Swap the AI or lose the device: the suit stays.

## What you get

| | |
|---|---|
| **Profile** | A CLAUDE.md-style profile delivered to every client as MCP `instructions`. |
| **Notes (second brain)** | Markdown notes on the server with search, per-folder write rules for the AI, and a git commit for every write (roll back any AI edit). Web viewer with a file tree and a live graph. |
| **Skills** | Skill folders on the server, exposed as MCP prompts (slash commands in Claude Code) and `get_skill`. |
| **All your MCPs behind `self`** | Remote MCPs by URL, and npm / PyPI / Docker MCP packages run in isolated containers (Cloud mode; Local mode runs remote MCPs only for now). Tools are tiered (pinned, catalog, search) so 300 tools do not flood the model's context. Adding one makes it usable in every client at once. |
| **Vault** | Passwords, tokens, cards, TOTP seeds, encrypted with a master password only you know, in a separate daemon. The AI can *use* a secret (the server injects it) without seeing it. |
| **Messengers and mail** | Built-in Telegram (your user account, login by code) and any IMAP/SMTP mailbox. Tested against fakes and a local mail server; a live Telegram run is pending. |
| **Analytics** | Every tool call logged (client, tool, duration, result) with per-MCP statistics; frequent tools are pinned automatically. |
| **Guest share links** | Share a space (notes, files, use-only secrets, a thread) with someone who does not run SelfMCP: they paste one line into their own AI. |
| **Per-device access** | Each device or client gets On / No sending / Read only / Off per MCP, enforced on the server ("the phone may read mail, not send it"). |
| **Your rules for the AI** | What your AI may do without asking (send, reveal, install) is a setting: Full access, Balanced or Strict, per action and per MCP. Approvals use a passkey or an authenticator code. |

## Screenshots

All screenshots come from a local demo stack with synthetic data.

| | |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/home-dark.webp"><img alt="Home" src="docs/assets/screenshots/home-light.webp"></picture><br>**Home**: what needs you, recent calls, vault state | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-list-dark.webp"><img alt="MCP list" src="docs/assets/screenshots/mcp-list-light.webp"></picture><br>**MCP**: every server, its tools, network and usage |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-page-dark.webp"><img alt="MCP page" src="docs/assets/screenshots/mcp-page-light.webp"></picture><br>**One MCP**: calls, errors, timing, which devices may use it | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-add-dark.webp"><img alt="Add MCP" src="docs/assets/screenshots/mcp-add-light.webp"></picture><br>**Add MCP**: paste a URL, an `npx`/`uvx` command or a config block |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/review-dark.webp"><img alt="Review" src="docs/assets/screenshots/review-light.webp"></picture><br>**Review**: what it is and what it can reach, before anything runs | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/approval-dark.webp"><img alt="Approval sheet" src="docs/assets/screenshots/approval-light.webp"></picture><br>**Approval**: passkey or authenticator code |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/vault-dark.webp"><img alt="Vault" src="docs/assets/screenshots/vault-light.webp"></picture><br>**Vault**: names only in lists; values after a passkey or code | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/devices-dark.webp"><img alt="Device access" src="docs/assets/screenshots/devices-light.webp"></picture><br>**Devices & access**: what AI on this phone may use |

<p align="center">
  <img alt="Notes graph: hover a note to light up its links" src="docs/assets/demo-notes-graph.gif" width="720">
  <br><sub>Notes graph: hover a note to light up its neighbours; click to read, double-click to open.</sub>
</p>

## Quick start

No release is published yet, so both paths below run from a checkout of this repository
(needs [uv](https://docs.astral.sh/uv/) and Docker). The one-line installer for people who are
not developers is written and tested against a disposable fake VPS; it gets a version number
with the first release.

### Cloud: your own VPS (recommended)

A fresh Ubuntu 24.04 or 26.04 server with 2 GB RAM or more, reachable over SSH. The installer
sets up Docker, the stack, HTTPS (a free `<ip>.sslip.io` name with Let's Encrypt unless you give
a domain), an SSH key instead of the password and a firewall, then opens a local wizard for the
owner account and the migration of your notes, skills and MCP configs.

```sh
uv run selfmcp-install dry-run --out build/dryrun/report.md   # optional: see what it would move, changes nothing
uv run selfmcp-install start --host 203.0.113.10 --user root   # your server's address and SSH user
uv run selfmcp-install status --wait 480                        # repeat until DONE or NEEDS_USER: <what to do>
```

Until a release pins the server image, `start` asks for one (`--app-image`); see
[deploy/README.md](deploy/README.md).

### Local: only this computer (Docker Desktop)

The same stack on `http://127.0.0.1:<port>`; every client on this computer can use it, the phone
cannot (no tunnel in alpha).

```sh
docker build -f deploy/images/app.Dockerfile -t selfmcp-app:local .
docker build -f packages/vaultd/Dockerfile -t selfmcp-vaultd:local .
uv run selfmcp-install start --local --app-image selfmcp-app:local --vaultd-image selfmcp-vaultd:local
uv run selfmcp-install status --wait 480
```

Stack only, without migrating anything: `make local-up LOCAL_PORT=8765`, then `make local-token`.
Details, undo and limits: [docs/LOCAL-QUICKSTART.md](docs/LOCAL-QUICKSTART.md).

### For AI agents: install SelfMCP

The user writes something like `Install SelfMCP on my server 203.0.113.10, user root`. Run the block for your shell with their address and user (`<X.Y.Z>` = the release version; none is published yet). Use `uv` only by the absolute path shown, never pip or the system Python. If the user pasted an SSH password, never put it in a command: pipe it to `start` and add `--password-stdin`. Better: leave it out, the installer window asks for it. Repeat the `status` line until it prints `DONE` or `NEEDS_USER: <instruction>`, and tell the user that instruction word for word. Codex: ask the user to approve exactly these commands with network and file access (the installer connects to the server over SSH and writes `~/.selfmcp`). No server, only this computer with Docker Desktop: use `start --local` instead of `--host ... --user ...`.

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

## Connect your AI

The installer adds `self` to Claude Code and Codex on the computer it runs on. By hand
(`https://203-0-113-10.sslip.io/mcp` stands for your server's address; Local mode uses
`http://127.0.0.1:<port>/mcp`):

| Client | How |
|---|---|
| **Claude Code** | `claude mcp add --transport http --scope user self https://203-0-113-10.sslip.io/mcp`, then `/mcp` → `self` → Authenticate (password + authenticator code in the browser). |
| **claude.ai** (web, desktop, mobile) | Settings → Connectors → Add custom connector → paste the `/mcp` URL → sign in. |
| **Codex** | Add `[mcp_servers.self]` with `url = "https://203-0-113-10.sslip.io/mcp"` to `~/.codex/config.toml`, then `codex mcp login self`. |

Check: ask your AI "what can self do?"; it calls `overview`. Real-client sign-in is part of the
alpha verification still in progress (PLAN B2): if a step fails, please open an issue.

MCPs that must stay on your computer (browser control with your profile, Figma desktop, Safari,
AppleScript, local files) stay in the client config next to `self`; the hub records them as
capabilities of that device.

## How it works

```mermaid
flowchart LR
  subgraph Clients
    CC[Claude Code]
    CA[claude.ai web / mobile]
    CX[Codex]
  end
  subgraph Server["Your server (Docker)"]
    CADDY[Caddy: HTTPS]
    APP["app: MCP front, OAuth 2.1,<br/>catalog + tiering, gateway,<br/>notes, skills, panel"]
    VAULTD["vaultd: keys in RAM,<br/>separate process"]
    ORCH["orchestrator: only holder<br/>of docker.sock"]
    PG[(Postgres)]
    RUN["MCP runners:<br/>one container each,<br/>own network + limits"]
  end
  REM[Remote MCPs<br/>over HTTPS]
  CC & CA & CX -->|"one MCP: self"| CADDY --> APP
  APP <-->|Unix socket| VAULTD
  APP --> PG
  APP --> ORCH --> RUN
  APP --> REM
```

One codebase and one image for Cloud and Local mode; they differ only by config. Moving between
them is `selfmcp export` → `selfmcp import`. Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md);
every decision has a record in [docs/decisions/](docs/decisions/).

## Security model, in short

- **One owner per server.** Sign-in is OAuth 2.1 with password + authenticator code (passkeys for
  approvals); each client gets its own revocable token.
- **Vault keys never leave `vaultd`.** Master password → Argon2id → key that wraps the vault key;
  items are AES-256-GCM. The app talks to `vaultd` over a Unix socket checked by peer uid. The
  vault re-locks after 7 days without any tool call (configurable). Values are scrubbed from logs.
- **What the AI may do alone is your setting**, enforced on the server, not in the prompt.
  Floors no setting removes: guests never get these powers, every call is logged, a vault value
  is never shown while the vault is locked, lowering protection needs a passkey or a code.
- **Every MCP package runs in its own container** with memory limits and its own network
  (no network, public HTTPS, or an allow list); only the orchestrator touches Docker. Remote MCP
  URLs are checked against private and internal addresses.
- **Every note write by an AI is a git commit**; deletes on your computer only ever move files to
  the OS Trash.
- **Anonymous aggregated statistics are on by default** and disclosed at install: the wizard
  shows exactly what is sent and you can say no before anything leaves the server.
  Details: [docs/TELEMETRY.md](docs/TELEMETRY.md).

Found a vulnerability? Please report it privately to the maintainers, not in a public issue.

## Roadmap

| Stage | Scope | State |
|---|---|---|
| **Alpha** M1-M7 | MCP front + tiering, OAuth, gateway, notes, call log (M1); devices, connector core, runners (M2a); Telegram, notify, relay (M2b); vault, approvals, panel (M3); catalog, skills, profile, files, live connectors (M4); installer for macOS + Windows, Cloud + Local (M5); signed updates, backups, export/import, statistics (M6); spaces and guest share links (M7) | **built, tests pass locally**; open: CI on GitHub, real-client verification, Windows run, live Telegram, first release |
| Alpha gate | model-quality evals, all end-to-end tests green, manual matrix macOS + Windows × Claude Code / claude.ai / Codex | not started |
| **Beta** (M8) | federation: two servers share a group by invite link; guest link → federation; `deploy` of small sites and bots; relay calls to a local-only MCP on another device; Local + tunnel; Claude Desktop extension | planned |
| Later | ChatGPT and Cursor polish, WhatsApp / Slack / Discord, a public directory, a shared public wiki | ideas |

## Contributing

Issues and pull requests are welcome once the repository is public.

```sh
make sync        # install the workspace (uv)
make test-unit   # unit tests, no Docker
make ci-local    # lint, mypy, licences, unit + DB + integration tests (needs Docker)
```

Before you start, read [CLAUDE.md](CLAUDE.md) / [AGENTS.md](AGENTS.md) (short rules for humans and
agents), [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) (scope) and the ADRs that touch your module.
English everywhere; one module = one folder with its own README; no personal data, IPs or real
secrets anywhere, including tests (`make secrets-scan`).

## License

[AGPL-3.0-only](https://www.gnu.org/licenses/agpl-3.0). If you run a modified SelfMCP as a service
for others, you share your changes under the same license.
