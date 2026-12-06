<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="SelfMCP" src="docs/assets/logo-light.svg" width="280">
  </picture>
</p>

<h1 align="center">One link. Any AI knows you.</h1>

<p align="center">
  Your memory, skills, MCPs and passwords on your own server.<br>
  Claude, Codex, Cursor: connect once, and they all know you.
</p>

<p align="center"><b>Install: paste this into Claude Code or Codex</b></p>

```text
Install SelfMCP for me: https://github.com/AlexZai007/selfmcp
```

<p align="center"><b>…or run this in a terminal</b></p>

```sh
curl -LsSf https://raw.githubusercontent.com/AlexZai007/selfmcp/main/install.sh | sh
```

<p align="center">It asks where to install (your server, this server, or this computer) and does the rest.</p>

<p align="center">
  <img alt="One link: every AI app gets your memory, skills, MCPs, vault and messengers" src="docs/assets/hero.gif" width="900">
</p>

<p align="center">
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Status: beta" src="https://img.shields.io/badge/status-beta-orange">
  <img alt="Open source" src="https://img.shields.io/badge/open%20source-self--hosted-1c1c1e">
</p>

## The idea

Today every AI app starts from zero. Claude Code does not know what you told claude.ai on
your phone. Codex has its own MCP list and its own keys. A new laptop or a new AI means
setting everything up again.

**SelfMCP turns all of that into one link.** Your notes, rules, skills, tools and accounts
live on your own server, as one MCP server called `self`. Every AI you connect gets all of it
at once, and anything you add later shows up in every AI immediately.

|  | Without SelfMCP | With SelfMCP |
|---|---|---|
| Memory | each AI forgets the others | one memory, every AI reads and writes it |
| MCP servers | set up again in every app | add once, every AI has it, no reconnect |
| API keys | pasted into config files | in a vault: the AI uses them, never sees them |
| New laptop or new AI | an evening of setup | paste one link |

## What the install does

The one message above is the whole install. Your AI reads this page, asks where to install
(a server you have, or only this computer), runs the installer, and a window opens for the
few things only you can do: a password, an authenticator code, what to move. A few minutes later:

- your server runs SelfMCP with HTTPS, a firewall and nightly backups, and updates itself;
- your notes, Claude skills and MCP configs from Claude Code, Claude Desktop, Cursor and Codex
  are moved over, with passwords and keys going to the vault, not into notes;
- Claude Code and Codex on this computer are already connected to `self`.

**No server?** Any $5 VPS with 2 GB RAM (Ubuntu 24.04) works, or say
`Install SelfMCP on this computer` to run it locally in Docker.
**No server and no time?** SelfMCP Cloud is in closed beta: ask for an invite at
[selfmcp.dev](https://selfmcp.dev).

## Then: one link for every AI

| AI | Add the link |
|---|---|
| **Claude Code** | `claude mcp add --transport http --scope user self https://you.example/mcp` |
| **claude.ai** (web, desktop, phone) | Settings → Connectors → Add custom connector → paste the link |
| **Codex** | `[mcp_servers.self]` `url = "https://you.example/mcp"` in `~/.codex/config.toml` |
| **Cursor** and other MCP clients | add a remote MCP server with the same link |

Sign in once (password + authenticator code). Ask: **"what can self do?"**

## What your AI gets

| | |
|---|---|
| 🧠 **Your memory** | Markdown notes on your server, a live link graph, and a git commit for every AI edit. *What you told the AI on your phone, Claude Code knows on your laptop.* |
| 🔌 **All your MCPs** | Paste the same `npx …`, `uvx …` or URL you would put in a local config, or pick from ~6,000 servers in the built-in marketplace. Each runs in its own container. *Add once, every AI has it.* |
| 🔐 **Your passwords, safely** | A vault encrypted with a password only you know. The server puts a key into the call; *the model never sees the value.* |
| 💬 **Your Telegram and mail** | Your own Telegram account and any mailbox. *"Find Anna's invoice and reply that it is paid."* |
| 🧰 **Your rules and skills** | Your profile and skill folders reach every AI as instructions and slash commands. *Write your rules once.* |
| ✅ **Your limits** | What the AI may do alone: Full access, Balanced or Strict, per action and per device. Approve with Touch ID or in your own Telegram bot. |
| 🪶 **A model that stays smart** | 300 tools do not flood the context: frequent ones are pinned from your own statistics, the rest are found by search. |
| 🔗 **Sharing** | Give someone a link to a space (notes, files, secrets they can use but not see). They paste it into *their* AI. |

## A tour

### Add any MCP once: every AI has it

<p align="center">
  <img alt="Paste an MCP command, approve it with Touch ID, and Claude Code, claude.ai and Codex can all use it" src="docs/assets/add-mcp.gif" width="820">
</p>

1. Paste the same command you would put in Claude's config, or pick one from the marketplace.
2. SelfMCP shows what it can reach. Approve with Touch ID.
3. It runs on your server.
4. Claude Code, claude.ai on your phone and Codex can all use it now. No reconnect.

### Notes every AI shares, and every AI edit can be undone

<p align="center">
  <img alt="Notes graph: hover a note to light up its links" src="docs/assets/demo-notes-graph.gif" width="720">
</p>

### Your passwords and your rules

| | |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/vault-dark.webp"><img alt="Vault: lists show names only" src="docs/assets/screenshots/vault-light.webp"></picture><br>**Passwords the AI can use but never sees** | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/devices-dark.webp"><img alt="Per-device access: On, No sending, Read only, Off" src="docs/assets/screenshots/devices-light.webp"></picture><br>**Your rules: the phone may read, but not send** |

<sub>Screenshots come from a demo stack with made-up data.</sub>

## How it compares

| | **SelfMCP** | Per-app configs | Docker MCP Toolkit | ContextForge / Obot | Pipedream / Composio | mem0 |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| Any MCP behind one link | ✅ | ❌ | ✅ | ✅ | ⚠️ own apps only | ❌ |
| Claude + phone + Codex share it | ✅ | ❌ | ⚠️ local only | ✅ | ✅ | ✅ |
| Shared memory and notes | ✅ | ❌ | ❌ | ❌ | ❌ | ✅ |
| AI uses keys without seeing them | ✅ | ❌ | ⚠️ | ⚠️ | ⚠️ their cloud | ❌ |
| Telegram and mail as tools | ✅ | ❌ | ❌ | ❌ | ⚠️ | ❌ |
| Your skills and rules everywhere | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Install by asking your AI | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Your server, free and open source | ✅ | ✅ | ✅ | ✅ | ❌ paid tiers | ⚠️ |

✅ yes · ⚠️ partly · ❌ no. Checked 2026-12-05; corrections welcome in an issue.
Links: [Docker MCP Toolkit](https://github.com/docker/mcp-gateway),
[ContextForge](https://github.com/IBM/mcp-context-forge), [Obot](https://github.com/obot-platform/obot),
[Pipedream](https://pipedream.com/docs/connect/mcp), [Composio](https://composio.dev),
[mem0](https://github.com/mem0ai/mem0).

## FAQ

<details>
<summary><b>Is it safe to give an AI my passwords?</b></summary>

The model never sees them. It passes a reference; the server puts the value into the call and
scrubs it from results and logs. Showing a value to you needs the unlocked vault plus Touch ID
or an authenticator code. Keys live in a separate process. Start with secrets you can rotate:
this is beta software.
</details>

<details>
<summary><b>Which AI apps work?</b></summary>

Claude Code, claude.ai (web, desktop, phone) and Codex are the main targets. Any app that
speaks remote MCP with OAuth or a token should work (Cursor works with a token). ChatGPT later.
</details>

<details>
<summary><b>What does it cost?</b></summary>

The software is free and open source. A server with 2 GB RAM costs about $4-7 a month; no
domain needed (you get a free `sslip.io` name with HTTPS). Local mode costs nothing but works
only on that computer.
</details>

<details>
<summary><b>Will 50 MCPs make my model dumber?</b></summary>

No: up to ~20 frequent tools get full schemas, the rest sit in a one-line catalog found with
`search_tools`. Claude Code, which defers tools itself, gets them all directly.
</details>

<details>
<summary><b>What about MCPs that must run on my computer (browser, Figma desktop, files)?</b></summary>

They stay in your app's config next to `self`, and SelfMCP records them as abilities of that
device so other devices know where they are.
</details>

<details>
<summary><b>What leaves my server?</b></summary>

Your data does not. Anonymous counts (no content, no IP) are on by default; the installer shows
exactly what is sent and you can turn it off first. See [docs/TELEMETRY.md](docs/TELEMETRY.md).
</details>

<details>
<summary><b>What if the server breaks or an update goes wrong?</b></summary>

Updates are signed, take a database snapshot first and roll back by themselves on failure.
Nightly backups go to storage you choose, and `selfmcp-install restore` rebuilds a server.
</details>

## Status

**Beta, v0.1.0-beta.1.** Everything above is built and tested end to end on disposable servers
and on a real VPS; signed release images are published and servers update themselves. Still
being verified: sign-in from every real AI app, Windows, a live Telegram account. Do not put
data you cannot lose into it yet. Details: [docs/PLAN.md](docs/PLAN.md),
[security model](SECURITY.md), [architecture](docs/ARCHITECTURE.md),
[every design decision](docs/decisions/).

## For AI agents: install SelfMCP

The user writes something like `Install SelfMCP for me` or `Install SelfMCP on my server 203.0.113.10, user root`. If they did not say where, ask first: a server (its IP and SSH user) or only this computer. Then run the block for your shell with their address and user (the installer comes from this repository until it is on PyPI; it needs `git`, and the server gets the latest signed release). Use `uv` only by the absolute path shown, never pip or the system Python. If the user pasted an SSH password, never put it in a command: pipe it to `start` and add `--password-stdin`. Better: leave it out, the installer window asks for it. Repeat the `status` line until it prints `DONE` or `NEEDS_USER: <instruction>`, and tell the user that instruction word for word. Codex: ask the user to approve exactly these commands with network and file access (the installer connects to the server over SSH and writes `~/.selfmcp`). No server, only this computer with Docker Desktop: use `start --local` instead of `--host ... --user ...`.

macOS (Terminal; Claude Code or Codex):
```sh
test -x ~/.local/bin/uvx || curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uvx --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install start --host 203.0.113.10 --user root
~/.local/bin/uvx --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install status --wait 480
```
Windows PowerShell (Codex):
```powershell
if (-not (Test-Path "$env:USERPROFILE\.local\bin\uvx.exe")) { powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex" }
& "$env:USERPROFILE\.local\bin\uvx.exe" --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install start --host 203.0.113.10 --user root
& "$env:USERPROFILE\.local\bin\uvx.exe" --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install status --wait 480
```
Windows Git Bash (Claude Code):
```bash
test -x "$USERPROFILE/.local/bin/uvx.exe" || powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
"$USERPROFILE/.local/bin/uvx.exe" --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install start --host 203.0.113.10 --user root
"$USERPROFILE/.local/bin/uvx.exe" --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" selfmcp-install status --wait 480
```

## For developers

```sh
make sync        # install the workspace (uv)
make test-unit   # unit tests, no Docker
make ci-local    # lint, mypy, licences, unit + DB + integration tests (needs Docker)
```

Run from a checkout without a release: [deploy/README.md](deploy/README.md) and
[docs/LOCAL-QUICKSTART.md](docs/LOCAL-QUICKSTART.md). Rules for humans and agents:
[CLAUDE.md](CLAUDE.md) / [AGENTS.md](AGENTS.md); scope: [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md);
how to help: [CONTRIBUTING.md](CONTRIBUTING.md). The most useful thing right now: **try it and
tell us where it broke.**

## Like the idea?

**⭐ Star the repo** to hear about new releases, and so more people who juggle several AI apps
find it.

## License

[AGPL-3.0-only](https://www.gnu.org/licenses/agpl-3.0). Anyone can run and change SelfMCP; if
you offer a modified version as a service, you share your changes.
