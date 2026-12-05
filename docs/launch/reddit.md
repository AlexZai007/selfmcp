# Reddit drafts

Not posted. Rules checked 2026-12-05; re-read the sidebar before posting, they change.

**Important for every subreddit:** r/mcp bans "AI generated slop", r/LocalLLaMA bans text that is
mostly AI-generated (translation is allowed if you say so). Treat these drafts as notes and
rewrite them in your own words; if you post a translation, say "translated with an LLM".
Always disclose you are the author. Never post the same text to several subreddits on one day.

| Subreddit | Key rules | Flair | When |
|---|---|---|---|
| r/mcp | self-promo allowed with disclosure; no waitlists / unreleased products; no AI slop | Showcase | Tue-Thu 13:00-15:00 UTC |
| r/ClaudeAI | rule 7: built with or for Claude by you; say **how Claude helped**; free to try (say so); no referral links; **karma > 100 to post** | the showcase / "Built with Claude" flair | Tue-Thu 13:00-15:00 UTC |
| r/selfhosted | rule 6: projects under 3 months old only in the weekly **New Project Megathread** (new thread every Thursday); rule 2: "production ready and have docs" | comment in the megathread, not a post | Thursday, after the thread appears |
| r/LocalLLaMA | self-promo ≤ 1/10 of your posts; no mostly AI-written text; must be about LLMs, ideally local models | Resources / Other | only if there is a real local-model angle |

## r/mcp

**Title:** `I built a self-hosted MCP hub: one "self" connector gives every client your MCPs, notes, vault and Telegram`

```
I'm the author. Disclosure up front.

Problem I had: Claude Code, claude.ai on my phone and Codex each kept their own MCP list,
keys and memory. Every new laptop or client = redo everything.

SelfMCP is one remote MCP server (Streamable HTTP + OAuth 2.1) that you run on a VPS or in
local Docker. Clients connect to it once. Behind it:

- upstream MCPs: remote by URL, or npm / PyPI / Docker packages, each in its own container with
  its own network policy (none / public HTTPS / allow list). You paste the same config block or
  `claude mcp add ...` line you use locally; config files and data folders work too;
- tiering so 300 tools don't flood context: ~20 pinned (auto-picked from call stats), the rest in
  a one-line catalog in the instructions + search_tools / get_tool / call_tool. Adding an
  upstream doesn't change the exposed tools, so no client reconnects;
- notes (Markdown, git commit per write), skills as MCP prompts, a profile as instructions;
- a vault in a separate process; the model passes a reference and the server injects the value;
- per-device rules (On / No sending / Read only / Off per MCP), enforced server-side;
- a call log with per-MCP stats.

Status, honestly: alpha, no release on PyPI yet, you run it from a checkout. Built and tested
locally and on a test VPS; real claude.ai / Codex sign-in is being verified.

Repo (AGPL-3.0): https://github.com/AlexZai007/selfmcp

Questions I'd love opinions on: is tiering the right answer to tool bloat, or do you prefer
per-client filtering? And which MCP should I test next?
```

## r/ClaudeAI

**Title:** `I built (with Claude Code) a self-hosted "exosuit" so Claude Code, claude.ai mobile and Codex share one memory and one set of MCPs`

```
Author here. Free and open source (AGPL), nothing to buy, no referral links.

What it does: one MCP connector, "self", on your own server. Add it to Claude Code and to
claude.ai (Settings → Connectors) once, and both get the same notes/memory, skills, every MCP
server you added, a password vault the model uses without seeing values, and your Telegram and
mail. claude.ai on the phone suddenly knows what you told Claude Code on the laptop.

How Claude helped (rule 7): [WRITE THIS YOURSELF: e.g. Claude Code wrote most of the code under
my design; how you organised agents in parallel workstreams; 100 decision records; what it was
bad at; what you had to fix by hand.]

Free to try: it's a checkout + Docker for now (alpha, no PyPI release yet). Local mode runs on
your computer only; Cloud mode needs a ~$5 VPS.

https://github.com/AlexZai007/selfmcp

Feedback very welcome, especially from people who use Claude on several devices.
```

## r/selfhosted (comment in the New Project Megathread)

```
SelfMCP: a self-hosted hub for AI assistants (MCP). One connector for Claude Code / claude.ai /
Codex that carries your notes (Markdown + git), MCP servers (each in its own container with
network limits), a password vault (separate process, Argon2id + AES-GCM), Telegram and IMAP
mail, with per-device access rules. Docker Compose stack: app, Postgres, Caddy (auto HTTPS via
sslip.io + Let's Encrypt), vaultd, orchestrator. Runs on a 2 GB VPS (~800 MiB idle) or locally.
Nightly restic backups, signed updates with rollback, export/import.

Alpha (no tagged release yet), AGPL-3.0, docs in the repo: https://github.com/AlexZai007/selfmcp
Telemetry: anonymous counts, on by default, shown and switchable in the install wizard.
```

Mention telemetry yourself: r/selfhosted will find it and ask anyway.

## r/LocalLLaMA (only with a real local angle)

Post only after checking that a local client (for example an MCP-capable client driving an
Ollama model) works with `self`, and lead with that: "your local model gets the same notes,
tools and vault as your cloud assistants". Without that test, skip this subreddit.
