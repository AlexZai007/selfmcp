<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="SelfMCP" src="docs/assets/logo-light.svg" width="300">
  </picture>
</p>

<h3 align="center">An exosuit for any AI.</h3>

<p align="center">
  Connect Claude Code, claude.ai or Codex to <b>one</b> MCP server called <code>self</code>, and it
  already has your memory, notes, skills, every MCP server you use, your passwords and your
  messengers. On a server you own.<br>
  <b>Swap the AI or the device: the suit stays.</b>
</p>

<p align="center">
  <a href="https://www.gnu.org/licenses/agpl-3.0"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Status: alpha" src="https://img.shields.io/badge/status-alpha-orange">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776ab">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-remote%20server-1c1c1e">
  <img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-Docker-2496ed">
</p>

<p align="center">
  <a href="#what-you-get">What you get</a> ·
  <a href="#how-it-works-in-30-seconds">How it works</a> ·
  <a href="#how-it-compares">Compare</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#roadmap">Roadmap</a>
</p>

<p align="center">
  <img alt="Paste an MCP command, approve it, and it is on every client" src="docs/assets/demo-add-mcp.gif" width="900">
  <br><sub>Paste the same <code>claude mcp add …</code> line you would put in a local config, approve it, done: every AI client
  connected to <code>self</code> can use it, without reconnecting. (<a href="docs/assets/demo-add-mcp.mp4">MP4</a>)</sub>
</p>

> [!WARNING]
> **Beta (v0.1.0-beta.1).** Milestones M1-M7 are built and pass their tests locally, and the
> stack runs on a disposable test VPS with real MCP packages. Signed release images are on
> GHCR; the installer is not on PyPI yet (it runs from this repository). Still open: CI on
> GitHub is not green yet, sign-in from real Claude Code / claude.ai / Codex sessions is
> being verified, and Windows has not been run. Do not put data you cannot
> lose into it yet. Full status: [docs/PLAN.md](docs/PLAN.md) and [what is verified](#what-is-verified-and-what-is-not).

## In plain words

Every AI app you use starts from scratch: it does not know your notes, your tools or your
passwords, and you set each one up again on every laptop, phone and new AI.
**SelfMCP is a small server you own that keeps all of that in one place**: your notes and
memory, your skills, every tool you connected (GitHub, Figma, search, …), a password vault and
your Telegram and mail. You connect any AI to it once with one link, and it already knows
everything; switch the AI or lose the laptop, and nothing is lost.

The rule the project is built on: **using AI through `self` must feel no different from local
MCPs, or like magic.** Anything you would paste into a local client config, you paste into
SelfMCP (or your AI passes it along). No dead ends: every error says what to do next.

## What you get

- 🧠 **One memory for every AI.** Markdown notes on your server, searchable by every client, with a
  web viewer, a live link graph and a git commit for every AI edit. *Your AI on the phone remembers
  what you told it on the laptop; any bad edit is one click to undo.*
- 🔌 **All your MCP servers behind one connector.** Remote MCPs by URL, npm / PyPI / Docker
  packages in their own containers. *Add an MCP once and it shows up in Claude Code, claude.ai and
  Codex at the same time, without reconnecting anything.*
- 🪶 **300 tools without a dumber model.** Tools are tiered (pinned, catalog, search) so the
  model's context is not flooded. *Frequently used tools are pinned automatically from your own
  call statistics.*
- 🔐 **A vault your AI can use but not read.** Passwords, tokens, cards and TOTP seeds encrypted
  with a master password only you know, in a separate process. *The server injects a secret into
  the call; the model never sees the value.*
- 💬 **Telegram and mail as tools.** Your own Telegram account (login by code) and any IMAP/SMTP
  mailbox. *"Find the invoice Anna sent last week and reply that it's paid" from any client.*
- 📱 **Per-device access.** Each device or client gets On / No sending / Read only / Off per MCP,
  enforced on the server. *The phone may read mail, not send it.*
- ✅ **Your rules for what the AI may do alone.** Full access, Balanced or Strict, per action and
  per MCP; approvals with a passkey or authenticator code. *Safety is a setting, not friction.*
- 🧰 **Skills and a profile everywhere.** Your CLAUDE.md-style profile reaches every client as MCP
  instructions; skill folders become slash commands. *Write your rules once.*
- 🔗 **Share with people who do not run SelfMCP.** Share a space (notes, files, use-only secrets, a
  thread) as a link they paste into their own AI; or a read-only public link to a note.
- 📊 **One place for MCP statistics.** Every call logged with client, tool, duration and result.
  *See what your AI actually does, and what fails.*
- 🚚 **Bring what you have.** The installer finds your notes, Claude Code skills and MCP configs
  from Claude Code, Claude Desktop, Cursor and Codex, moves secrets into the vault, and rewrites the
  client configs to just `self`. *Local deletes only ever go to the OS Trash.*

## How it works in 30 seconds

```mermaid
flowchart LR
  subgraph Before["Before: every AI starts from zero"]
    direction TB
    B1["Claude Code<br/>its own MCPs, keys, memory"]
    B2["claude.ai on the phone<br/>its own connectors"]
    B3["Codex<br/>its own config.toml"]
  end
  subgraph After["With SelfMCP: one suit, any AI"]
    direction LR
    A1["Claude Code"] --> S
    A2["claude.ai<br/>web + mobile"] --> S
    A3["Codex"] --> S
    S(("self<br/>your server")) --> N["notes + memory"]
    S --> K["skills + profile"]
    S --> M["all your MCPs"]
    S --> V["vault"]
    S --> T["Telegram + mail"]
  end
  Before ~~~ After
```

1. **Install** on a VPS you own (one command, or ask your AI to do it) or locally in Docker.
2. **Connect** each AI client once: one URL, sign in with password + authenticator code.
3. **Use it.** Ask "what can self do?". Paste MCP configs, write notes, store secrets: every
   client gets them at once.

## A tour

All screenshots come from a local demo stack with synthetic data; each has a dark-mode version.

### MCP hub: paste it, review it, every client has it

| | |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-list-dark.webp"><img alt="MCP list" src="docs/assets/screenshots/mcp-list-light.webp"></picture><br>**Every server**, its tools, network and usage | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-add-dark.webp"><img alt="Add MCP" src="docs/assets/screenshots/mcp-add-light.webp"></picture><br>**Add**: paste a URL, an `npx` / `uvx` command or a config block |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/review-dark.webp"><img alt="Review" src="docs/assets/screenshots/review-light.webp"></picture><br>**Review**: what it is and what it can reach, before anything runs | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/mcp-page-dark.webp"><img alt="MCP page" src="docs/assets/screenshots/mcp-page-light.webp"></picture><br>**One MCP**: calls, errors, timing, which devices may use it |

Each MCP package runs in its own container with memory limits and its own network (none, public
HTTPS, or an allow list). Config files and data folders work like they do locally; you can run
two copies of one MCP with different accounts.

### Vault: the AI uses secrets, you see them

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/vault-dark.webp"><img alt="Vault" src="docs/assets/screenshots/vault-light.webp" width="720"></picture>

Names only in lists; a value is shown after a passkey or an authenticator code. Keys live in a
separate `vaultd` process; the vault re-locks after 7 days without any tool call (configurable).

### Notes: a second brain every AI shares

<p>
  <img alt="Notes graph: hover a note to light up its links" src="docs/assets/demo-notes-graph.gif" width="720">
</p>

Search, per-folder write rules for the AI (read only, append only, full), a file manager, and an
Obsidian-style graph of `[[wikilinks]]`. Every write is a git commit, so any AI edit can be
reverted.

### Per-device access and approvals

| | |
|---|---|
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/devices-dark.webp"><img alt="Device access" src="docs/assets/screenshots/devices-light.webp"></picture><br>**Devices & access**: what AI on this phone may use | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/approval-dark.webp"><img alt="Approval sheet" src="docs/assets/screenshots/approval-light.webp"></picture><br>**Approval**: passkey or authenticator code |

### Sharing with people and their AI

Pick a space (notes, files, use-only secrets, a shared thread), choose permissions and an expiry,
and SelfMCP gives you a one-line prompt for the other person. They paste it into **their own**
Claude Code, claude.ai or Codex and get a scoped MCP endpoint: only that space, only those rights,
every action logged for you, revocable at any time. A single note or folder can also get a
read-only public web link.

### Home

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshots/home-dark.webp"><img alt="Home" src="docs/assets/screenshots/home-light.webp" width="720"></picture>

What needs you, recent calls, vault state.

## How it compares

SelfMCP is not the only way to share MCP servers. It is the one that tries to carry **you**
(memory, secrets, messengers, rules) and not only tools. Facts below were checked on
2026-12-05; corrections are welcome in an issue.

| | Many MCPs behind one URL | Works across Claude, claude.ai mobile and Codex | Memory / notes | AI uses secrets without seeing them | Per-device rules | Hosting | License / price |
|---|---|---|---|---|---|---|---|
| **SelfMCP** | yes, incl. npm / PyPI / Docker packages in containers | yes, one remote URL + OAuth | yes: Markdown, git history, graph | yes: separate vault process, injected per call | yes | your VPS or local Docker | AGPL-3.0, free (you pay for the VPS) |
| Per-client configs | no, each client keeps its own list | partly: claude.ai connectors follow your Claude account to Claude apps and Claude Code; nothing crosses vendors | no | no: keys sit in each config or env | manual, per client | each client | free |
| [Docker MCP Toolkit / Gateway](https://github.com/docker/mcp-gateway) | yes (profiles), each server in a container | local first; a public URL with sign-in is up to you | no | close: Docker secret store, injected into containers | per-profile tool allow list | your computer | MIT, free |
| [MetaMCP](https://github.com/metatool-ai/metamcp) | yes (namespaces, middleware) | yes (SSE / Streamable HTTP, OAuth) | no | env references | per endpoint tool filters | self-host, Docker | MIT; **archived 2026-11-12** |
| [IBM ContextForge](https://github.com/IBM/mcp-context-forge) | yes (virtual servers, MCP + A2A + REST) | yes (JWT, OAuth, SSO) | no | stored credentials, encrypted | virtual servers, RBAC | self-host (PyPI, Docker, Helm) | Apache-2.0, free; built for teams |
| [Obot](https://github.com/obot-platform/obot) | yes (catalog, hosts npx / uvx / Docker) | yes | no | kept server-side, not handed to clients | per user / group policies | self-host (Docker, Kubernetes) | MIT; Enterprise licence for more |
| [Pipedream MCP](https://pipedream.com/docs/connect/mcp) / [Composio](https://composio.dev) | their own app integrations (thousands), not any MCP | yes, hosted URL | no | managed OAuth on their cloud | no | their cloud | free tiers, then paid |
| [mem0](https://github.com/mem0ai/mem0) | no, memory only | yes (hosted MCP with an API key) | yes: vector memory, not files you own and edit | no | no | cloud or self-host | Apache-2.0; cloud free tier, then paid |

Smithery used to host MCP servers and a gateway; after joining Arcade it shut hosting down on
2026-10-31 and keeps a directory only ([smithery.ai/future](https://smithery.ai/future)).

**Pick something else if** you run a team and need SSO and RBAC (ContextForge, Obot), you only
want local tool isolation on one computer (Docker MCP Toolkit), or you want thousands of SaaS
integrations without running a server (Pipedream, Composio). **Pick SelfMCP if** you are one
person who uses several AI apps and devices and wants them all to know the same things.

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

The user writes something like `Install SelfMCP on my server 203.0.113.10, user root`. Run the block for your shell with their address and user (the installer comes from this repository until it is on PyPI; it needs `git`, and the server gets the latest signed release). Use `uv` only by the absolute path shown, never pip or the system Python. If the user pasted an SSH password, never put it in a command: pipe it to `start` and add `--password-stdin`. Better: leave it out, the installer window asks for it. Repeat the `status` line until it prints `DONE` or `NEEDS_USER: <instruction>`, and tell the user that instruction word for word. Codex: ask the user to approve exactly these commands with network and file access (the installer connects to the server over SSH and writes `~/.selfmcp`). No server, only this computer with Docker Desktop: use `start --local` instead of `--host ... --user ...`.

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

## Architecture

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
every decision has a record in [docs/decisions/](docs/decisions/) (100 so far).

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

Found a vulnerability? Please report it privately: [SECURITY.md](SECURITY.md).

## What is verified and what is not

| Verified | Not yet |
|---|---|
| `make ci-local` green on macOS + Linux containers: lint, strict mypy, unit, Postgres, integration tests | CI green on GitHub (it runs; some jobs still fail) |
| Full install end to end against a disposable fake VPS, over HTTPS, and in Local mode with the vault | A run on Windows (installer and Docker Desktop + WSL 2) |
| Real install on a disposable test VPS: Let's Encrypt certificates for sslip.io and a bare IP, a real PyPI MCP package with a config file in a runner | OAuth sign-in from real Claude Code, claude.ai and Codex sessions (in progress) |
| Backup → destroy a fake VPS → restore, with vault unlock and notes history | A live Telegram account (MTProto is tested against fakes) |
| Gitleaks over the full git history: clean | Model-quality evals with real models; a published package and images |

## FAQ

<details>
<summary><b>Is it safe to give an AI access to my passwords?</b></summary>

The model never needs to see them. When a tool needs a token, the AI passes a reference and the
server injects the value inside the call; values are scrubbed from results and logs. Revealing a
value to you needs the vault unlocked plus a passkey or authenticator code, and the default for
what the AI may do alone is your setting. It is still alpha software: start with secrets you can
rotate.
</details>

<details>
<summary><b>Which AI clients work?</b></summary>

Built for **Claude Code, claude.ai (web, desktop, mobile) and Codex**. Any client that speaks
remote MCP with OAuth or a static bearer token should work (Cursor has been called with a static
token in tests). ChatGPT and Cursor polish are later.
</details>

<details>
<summary><b>What does self-hosting cost?</b></summary>

The software is free. Cloud mode needs a VPS with 2 GB RAM; at common budget providers that is
roughly $4-7 a month. The idle stack uses about 800 MiB. Local mode costs nothing but works only
on that computer. You do not need a domain: the installer uses a free `sslip.io` name.
</details>

<details>
<summary><b>Will 50 MCP servers make my model dumber?</b></summary>

That is the reason for tiering. Up to ~20 frequently used tools are exposed with full schemas;
the rest appear as one-line entries in a catalog and are found with `search_tools` (keyword +
semantic, English and Russian tags). Claude Code, which defers tools itself, gets them all
directly.
</details>

<details>
<summary><b>What about MCPs that must run on my computer (browser, Figma desktop, files)?</b></summary>

They stay in your client config next to `self`. SelfMCP records them as capabilities of that
device, so other devices know where they are. Relaying calls to them from another device is beta.
</details>

<details>
<summary><b>What leaves my server?</b></summary>

Your data does not. Anonymous aggregated statistics (counts, not content) are on by default; the
install wizard shows exactly what is sent and you can turn it off before anything is sent. See
[docs/TELEMETRY.md](docs/TELEMETRY.md).
</details>

<details>
<summary><b>What if my server goes down?</b></summary>

Your AI clients lose `self` until it is back; local-only MCPs keep working. Nightly backups
(notes, config, vault ciphertext) go to storage you choose, and `selfmcp-install restore`
rebuilds a server from them. Updates take a snapshot first and roll back on failure.
</details>

<details>
<summary><b>Why AGPL-3.0?</b></summary>

So that SelfMCP stays open: anyone can run and change it, and anyone who offers a modified version
as a service to others shares their changes.
</details>

## Roadmap

| Stage | Scope | State |
|---|---|---|
| **Alpha** M1-M7 | MCP front + tiering, OAuth, gateway, notes, call log; devices, connectors, runners; Telegram, mail; vault, approvals, panel; catalog, skills, profile, files; installer for macOS + Windows, Cloud + Local; signed updates, backups, export/import, statistics; spaces and guest share links | **built, tests pass locally**; open: CI on GitHub, real-client verification, Windows run, live Telegram, first release |
| Alpha gate | model-quality evals, all end-to-end tests green, manual matrix macOS + Windows × Claude Code / claude.ai / Codex | not started |
| **Beta** (M8) | federation: two servers share a group by invite link; guest link → federation; `deploy` of small sites and bots; relay calls to a local-only MCP on another device; Local + tunnel; Claude Desktop extension | planned |
| Later | ChatGPT and Cursor polish, WhatsApp / Slack / Discord, a public directory, a shared public wiki | ideas |

## Contributing

The most useful thing right now: **try it and tell us where it broke.** See
[CONTRIBUTING.md](CONTRIBUTING.md).

```sh
make sync        # install the workspace (uv)
make test-unit   # unit tests, no Docker
make ci-local    # lint, mypy, licences, unit + DB + integration tests (needs Docker)
```

Before you start, read [CLAUDE.md](CLAUDE.md) / [AGENTS.md](AGENTS.md) (short rules for humans and
agents), [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) (scope) and the ADRs that touch your module.

## Like the idea?

**⭐ Star the repo** so you hear about the first release, and so more people who juggle several
AI apps find it. Watch → Custom → Releases to get only release notes.

## License

[AGPL-3.0-only](https://www.gnu.org/licenses/agpl-3.0). If you run a modified SelfMCP as a service
for others, you share your changes under the same license.
