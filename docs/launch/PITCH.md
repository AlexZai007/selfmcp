# Positioning

## The problem in one breath

Every AI app starts from zero. Claude Code, claude.ai on the phone and Codex each keep their own
MCP servers, keys, instructions and memory; a new laptop or a new AI means setting it all up
again, and your notes, passwords and chats are not reachable from any of them.

## Three one-line pitches

| # | Pitch | Good for |
|---|---|---|
| A | **An exosuit for any AI.** Connect once, and every AI you use gets your memory, tools, keys and messengers, from a server you own. | README hero, Product Hunt, X: memorable image, says "any AI" and "you own it" |
| B | **Set up your AI once. Use it from every client and every device.** | Non-technical readers, Reddit titles: pure benefit, no jargon |
| C | **One MCP for every AI: your notes, skills, MCP servers, vault and Telegram behind a single self-hosted `self` connector.** | Hacker News, r/mcp, awesome lists: precise, technical, honest |

**Chosen for the README hero: A**, with C as the technical line right under it. The exosuit
image carries the core idea (the AI is swappable, the suit is yours and stays), A and C
together answer both "why should I care" and "what is it exactly".

## Three sentences for someone who uses AI but does not build it

> Every AI app you use starts from scratch: it does not know your notes, your tools or your
> passwords, and you set each one up again on every laptop, phone and new AI. SelfMCP is a
> small server you own that keeps all of that in one place: your notes and memory, your
> skills, every tool you connected (GitHub, Figma, search…), a password vault and your
> Telegram and mail. You connect any AI to it once with one link, and it already knows
> everything; switch the AI or lose the laptop, and nothing is lost.

## Short forms

| Length | Text |
|---|---|
| 60 chars (Product Hunt tagline) | `An exosuit for any AI: your memory, tools and keys, self-hosted` |
| GitHub description (≤ 350) | `An exosuit for any AI. One self-hosted MCP server (self) gives Claude Code, claude.ai and Codex your memory, notes, skills, all your MCP servers, a password vault and messengers, with per-device access. Swap the AI or the device: the suit stays.` |
| Tweet-length | `Every AI app starts from zero. SelfMCP is an exosuit for any AI: one self-hosted MCP that carries your notes, skills, MCP servers, passwords and Telegram into Claude Code, claude.ai and Codex. Swap the AI, the suit stays. Open source (AGPL), alpha.` |

## Words to use / avoid

| Use | Avoid |
|---|---|
| exosuit, the suit stays, one link, your server | "revolutionary", "AGI", "game-changer" |
| "alpha", "built and tested locally", "verifying with real clients" | "production-ready", "secure" without saying how |
| "uses a secret without seeing it" | "zero-knowledge" (it is not, the server injects the value) |
| "Claude Code, claude.ai, Codex" | "works with every AI" (ChatGPT and Cursor are later) |

## Suggested GitHub topics

`mcp`, `model-context-protocol`, `mcp-server`, `mcp-gateway`, `self-hosted`, `ai-agents`,
`claude`, `claude-code`, `codex`, `second-brain`, `personal-knowledge-management`,
`password-manager`, `telegram`, `oauth2`, `docker`, `python`, `llm`, `ai-memory`, `agpl`
(GitHub allows 20; pick the first 20 that still fit).

Command (run by the owner, not done automatically):

```sh
gh repo edit AlexZai007/selfmcp \
  --description "An exosuit for any AI. One self-hosted MCP server gives Claude Code, claude.ai and Codex your memory, notes, skills, all your MCP servers, a password vault and messengers. Swap the AI, the suit stays." \
  --add-topic mcp,model-context-protocol,mcp-server,mcp-gateway,self-hosted,ai-agents,claude,claude-code,codex,second-brain \
  --add-topic personal-knowledge-management,password-manager,telegram,docker,python,llm,ai-memory,oauth2,agpl
```
