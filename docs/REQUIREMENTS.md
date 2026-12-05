# SelfMCP — product requirements (alpha)

Status: agreed with the product owner on 2026-12-02; alpha scope and local-only MCPs changed on 2026-12-04 ([ADR 0083](decisions/0083-alpha-scope-m8-beta-local-only-mcps.md)). This file is the source of truth for scope. Keep it free of personal data: the repo becomes public.

## Principle #1: no difference from local MCPs, or magic (owner decision 2026-12-05)

Using AI through `self` must feel like no difference from using local MCPs — or like magic.
Security is good, but zero friction is the main point: the owner installs `self` and only
gains things (shared memory, shared projects, MCPs moved to the server) without new steps.
**When safety and simplicity conflict, choose the simple default and make the safe option a
setting.** Concretely: anything the owner can do in a local client config works by pasting
the same thing (or by the owner's AI passing it); there are no dead ends; every error says
what to do next. See [ADR 0096](decisions/0096-mcp-manager-vault-permissions-local-parity.md).

## One-line pitch

A personal "exosuit" for any AI: one self-hosted remote MCP server that any client (Claude Code, claude.ai web/mobile, Codex, later ChatGPT/Cursor) connects to with one command + login, and immediately gets the owner's profile, second brain (notes), skills, all their MCP servers, messengers/mail, a password vault, and usage analytics. Swap the AI or lose the device — the suit stays.

## Target user

People who work with AI daily but don't understand the internals. They want powerful features installed in one click: Telegram, mail, passwords, MCPs. Everything must be simple and self-explanatory.

## Hard non-functional requirements

1. **Exactly one MCP in the client** (`self`). SelfMCP is a hub: an MCP server to clients and an MCP client to upstream MCPs.
   **Deliberate exception: local-only MCPs** — those that drive the owner's own computer (browser control with the owner's profile, Blender, Figma desktop, Safari, AppleScript / macOS automation, computer use, local files, the owner's own local scripts) stay in the client config next to `self`. The hub records them as capabilities of that device, so other devices know where they are. Relaying a call from another device to that computer is beta.
2. **Must not make the model dumber or bloat context.** Tools are exposed in three tiers:
   - **Pinned** (≈10–20): full schemas, called directly like normal tools. Chosen automatically from call statistics (top by frequency; demoted after a week unused) plus manual pins in the panel.
   - **Catalog**: every other upstream tool as `name — one-line purpose` inside the server `instructions` (budget ≈3–5k tokens for ~300 tools). Full schema via `get_tool`, invoked via `call_tool`.
   - **Service**: `connect`, `status`, `search_tools`, `get_tool`, `call_tool`.
   - On connect of a new upstream, a cheap model generates RU/EN tags per tool ("generate_video" → "видео, ролик, анимация, clip"). `search_tools` is semantic + keyword.
   - Client modes: "full" (all tools direct; for Claude Code, which defers tools itself and supports `tools/list_changed`) and "compact" (pinned + catalog + service). Auto-detected per client, overridable.
   - Instructions always list what is connected so a fresh session knows its capabilities; rule "call search_tools before saying you can't".
3. **Adding a connection in the panel makes it usable in every client immediately**, without reconnecting (the exposed meta-tools never change; the catalog behind them does; also emit `tools/list_changed`).
4. **What the owner's AI may do without asking is the owner's setting** (panel → Permissions; [ADR 0096](decisions/0096-mcp-manager-vault-permissions-local-parity.md)). Default **Full access**: sends, vault reveals, MCP installs/removals and deletes happen directly. Presets Balanced (sending = draft → explicit confirmation; the rule before 0096) and Strict, plus per-action and per-MCP overrides. What asks can be approved in the panel or, per class where the owner chose "Telegram is enough", with a button in his own Telegram bot ([ADR 0102](decisions/0102-owner-telegram-bot-approvals.md)). Enforced server-side, not by prompt. Floors no setting removes: guests never get these powers; every call is logged; vault values are scrubbed from logs; a vault value is never shown while the vault is locked; lowering protection needs a passkey or code.
5. Every tool call is logged (client, tool, args hash, duration, result/error) — the single place of MCP statistics is a core product value.
6. Open source, license AGPL-3.0. **English everywhere**: code, comments, docs, commit messages, panel UI, installer prompts, tool descriptions. Panel strings kept in one place so translations can be added later (not in alpha). Tool tags still include RU synonyms for search.

## Modules

| Module | Requirement |
|---|---|
| Auth | OAuth 2.1 (with dynamic client registration, as MCP clients expect) — login + password + TOTP; per-client tokens, revocable; static bearer tokens for clients without OAuth |
| Profile | CLAUDE.md-like profile delivered via MCP `instructions` |
| Brain (notes) | Markdown notes on the server, search/read/write, per-folder write permissions enforced by server; every write = git commit (rollback any AI edit); web viewer |
| Skills | Skill folders on server; exposed as MCP prompts (slash commands in Claude Code) and `get_skill` |
| Gateway | Proxy remote MCPs (URL + token/OAuth), run stdio MCP packages (npm/PyPI) in isolated containers from a catalog with config forms, built-in clients |
| Messengers & mail | Built-in: Telegram (user account, login by code, read/search/parse chats, send via confirmation), any mailbox via IMAP/SMTP. Later: WhatsApp, Slack, Discord |
| Vault | Secrets (passwords, tokens, keys, cards, document photos) encrypted with a master password only the owner knows. Unlocks for a session; **re-asks the master password after N days of inactivity (default 7), where activity = any tool call from any client; configurable in settings.** Model can *use* a secret (server injects it) without seeing it where possible |
| Analytics | Per-server statistics page; drives auto-pinning. **Anonymous aggregated telemetry to the project is ON by default** (opt-out, disclosed clearly at install) |
| Hosting | `deploy` tool for small sites/bots (beta: simple container deploy on the same server) |
| Backups | Nightly: notes + config + vault ciphertext to a private git remote and/or separate storage; restore command |
| Updates | Auto-update from GitHub daily; snapshot before; automatic rollback on failure |
| Sharing ("Soul net") | Find other SelfMCP users and share precisely: create a **group** with a description ("everything related to Project X"), choose what goes in (notes, passwords, chats access), invite another person; shared items sync between their servers. Architecture: federation between servers (direct server-to-server with invite links) + optional central directory service for discovery. Beta: two servers, invite link, groups with selected items. Later: central directory, shared public wiki (AI research published and found/cited by other agents — collective brain) |

## Guest share links (alpha, growth-critical)

The owner can share a **space** (a group: selected notes/folders, files, secrets, chats, a shared thread) with someone who does **not** run SelfMCP.

1. Owner clicks "Share" on a space, picks permissions per item type: read / write notes, upload files, use (not see) selected secrets, read/post in the shared thread, call selected tools. Optional expiry; revocable any time.
2. SelfMCP shows a ready **mini-prompt** to copy, e.g. "Connect to the shared Project X space: run `claude mcp add --transport http projectx https://<host>/s/<token>`" plus equivalents for Codex and claude.ai connectors.
3. The guest pastes it into their own AI and gets a **scoped guest MCP endpoint**: only that space, only those permissions, with its own instructions (space description, conventions, who is who). Guest identity: link token + optional lightweight login (email magic link or OAuth) so actions are attributed.
4. Collaboration: guest and owner (and their agents) read/write the same notes, see each other's changes (git history with author), and talk in the space **thread** (messages from humans and agents, mentions, tasks).
5. Everything a guest does is logged and visible to the owner; outbound actions on the owner's accounts still require the owner's confirmation unless explicitly delegated.
6. Growth loop: the guest endpoint's instructions and the share page offer "get your own SelfMCP" with the one-line installer; when the guest installs, the space converts to a normal federated group between two servers (conversion: beta, with federation; until then the guest keeps using the link).

## Deployment modes (one codebase, one Docker image)

| Mode | Where it runs | Reach | Alpha? |
|---|---|---|---|
| **Cloud** (recommended) | Owner's VPS | Every client and device, phone included | Yes, primary |
| **Guest** | Nothing installed; scoped endpoint on someone's server via share link | Their AI clients | Yes |
| **Local** | Owner's computer (Docker), HTTP on localhost | Only that computer; no phone unless tunnelled | Yes (it is also our dev/test setup) |
| **Local + tunnel** | Local, exposed via Cloudflare Tunnel or Tailscale | Every device while the computer is on | Beta |
| **Desktop extension** | Packaged for Claude Desktop / Cowork one-click install (.mcpb) | Claude Desktop / Cowork | Beta |
| **Managed hosting** | Hosted by the project | Every device, no VPS needed | Later, possible paid tier |

Modes differ only by config (transport, auth, TLS, data path). Moving between modes = `selfmcp export` → `selfmcp import` (full backup incl. vault ciphertext).

## Installer — the final alpha test

A non-technical person pastes **one line** into their AI agent (Claude Code or Codex on their computer): GitHub URL + server IP + SSH login/password. Then, automatically:

1. Agent runs our installer (Python, cross-platform: **macOS and Windows in alpha**).
2. Installer provisions a fresh Ubuntu 24.04 or 26.04 VPS (≥2 GB RAM) over SSH: Docker, SelfMCP stack, HTTPS with a free hostname (`<ip>.sslip.io` + Let's Encrypt) unless a domain is given; hardening (SSH key instead of password, firewall).
3. Scans the local computer and migrates: Obsidian vaults, Claude Code CLAUDE.md/memory/skills, MCP configs from Claude Code / Claude Desktop / Cursor / Codex (re-created on the server, secrets moved into the vault), Telegram session (login by code).
4. Sensitive data filter: passwords/tokens/keys/cards in text and photos/scans of identity documents are moved to the vault, not into plain notes.
5. Asks the user, per group, whether to delete local copies / old MCP configs. "Delete" = move to OS Trash only, never permanent.
6. Rewrites local client configs so the only MCP is `self`, plus the local-only MCPs that must stay on the computer (hard requirement 1). The installer suggests per MCP whether to keep it on this computer or move it to the server, with the reason; the owner has the last word.
7. A few minutes later the user has all their context in the cloud, connected to the network, with password/mail/Telegram/access management.

## Test environment

Before touching any real computer: a local disposable "fresh VPS" (Docker container with sshd + Docker, privileged) and a synthetic "user home" fixture (fake Obsidian vault, fake ~/.claude, fake MCP configs for macOS and Windows path layouts, planted fake secrets and fake document images). The full install + migration must pass end-to-end there first. Real HTTPS / claude.ai checks later on a cheap rented VPS, never on a production server.

## Alpha scope

Alpha = milestones M1-M7 (owner decision 2026-12-04, ADR 0083).

In: everything above for Claude Code, claude.ai, Codex, except what is listed as beta; Telegram + IMAP mail; **guest share links with shared thread**; local-only MCPs kept in the client and recorded as device capabilities; macOS + Windows installer.
Out (beta): two-server sharing via invite (federation) and guest-to-federation conversion; `deploy` hosting; relay of calls from another device to a local-only MCP.
Out (beta+): ChatGPT, Cursor polish, WhatsApp/Slack/Discord, central directory, public collective wiki, multi-user per server.
