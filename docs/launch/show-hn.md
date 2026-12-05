# Show HN draft

Not posted. Post only after the owner says so, from his own account.

**Title** (≤ 80 chars, no hype words, no emoji):

```
Show HN: SelfMCP – one self-hosted MCP server that carries your AI setup everywhere
```

Alternatives:

- `Show HN: SelfMCP – an exosuit for any AI (notes, MCPs, vault, Telegram behind one MCP)`
- `Show HN: One MCP connector for Claude Code, claude.ai and Codex, on your own server`

**URL**: the GitHub repository.

**First comment** (post it right after submitting; HN readers want the story and the honest limits):

```
Hi HN, I built SelfMCP because every AI app I use starts from zero. Claude Code on the laptop,
claude.ai on the phone and Codex each keep their own MCP servers, keys and memory. A new laptop
or a new AI meant redoing all of it, and my notes, passwords and Telegram were reachable from
none of them.

SelfMCP is one remote MCP server you run on a cheap VPS (or locally in Docker). Every client
connects to it once ("self") and gets:

- notes as Markdown with a git commit per AI write, a web viewer and a link graph;
- all your other MCP servers behind it: remote ones by URL, npm/PyPI/Docker packages each in
  its own container with its own network policy. You paste the same `claude mcp add ...` line
  you would put in a local config;
- tool tiering (pinned / catalog / search) so 300 tools don't flood the context;
- a vault in a separate process: the AI passes a reference, the server injects the secret into
  the call, the model never sees the value;
- your Telegram account and IMAP/SMTP mail as tools;
- per-device rules ("the phone may read mail, not send it") enforced server-side;
- guest links: share a space (notes, files, use-only secrets) with someone who pastes one line
  into their own AI.

The design rule: it must feel no different from local MCPs, or like magic. When safety and
simplicity conflict, simple is the default and the safe option is a setting.

Honest status: alpha, no release yet. Everything is built and tested locally (fake VPS, real
Postgres, real Docker, backup/restore), and it runs on a disposable test VPS with real
Let's Encrypt certs. Still open: GitHub CI is not fully green, sign-in from real claude.ai /
Codex sessions is being verified, Windows hasn't been run, nothing is on PyPI. So today you run
it from a checkout.

Stack: Python 3.12, the official MCP SDK, Postgres, Caddy, Docker; AGPL-3.0. 100 decision
records in docs/decisions if you like reading why things are the way they are.

I'd love feedback on two things: the security model (docs/ARCHITECTURE.md, SECURITY.md) and
whether the "one MCP for every client" idea matches how you use AI.
```

**Timing**: studies disagree. A 2026 analysis of 188k Show HN posts found Monday 00:00 UTC best;
others point to weekend noon UTC, when there is less competition. Plan: **Sunday 12:00-14:00 UTC**,
and keep the whole day free to answer comments. Not on a US holiday.

**Write it in your own words.** Use this draft as notes; HN readers spot generated text fast.

**Rules to respect** (news.ycombinator.com/showhn.html):

- It must be something people can try; a README with a quick start is fine, a waitlist is not.
- Do not ask friends to upvote or comment; HN detects vote rings and kills the post.
- Answer every comment, calmly, especially the critical ones about security and AGPL.
- If it sinks, you may repost once after a while; or email hn@ycombinator.com to ask about the
  second-chance pool.
