# X / Twitter thread draft

Not posted. Attach `docs/assets/demo-add-mcp.mp4` to tweet 1 (video beats a link), the notes
graph GIF to tweet 4, a vault screenshot to tweet 5.

1/
Every AI app starts from zero.

Claude Code on the laptop, claude.ai on the phone, Codex: each with its own MCPs, keys and memory.

I built an exosuit for any AI. One self-hosted MCP called `self`. Swap the AI or the device, the suit stays. 🧵
[video: demo-add-mcp.mp4]

2/
Connect each client once (one URL + sign-in).

Then every AI you use gets:
- your notes and memory
- your skills and profile
- every MCP server you use
- a password vault
- your Telegram and mail

3/
Adding an MCP = paste the same `claude mcp add …` line you'd put in a local config.

It runs in its own container on your server and shows up in Claude Code, claude.ai and Codex at once. No reconnecting.

300 tools? Tiered, so the model's context stays small.

4/
Notes are Markdown with a git commit per AI edit. Any bad edit: one click to undo.

The phone remembers what you told the laptop.
[gif: demo-notes-graph.gif]

5/
The vault: your AI *uses* secrets without seeing them. The server injects the value into the call.

Plus per-device rules, enforced server-side: "the phone may read mail, not send it."
[image: vault screenshot]

6/
Share a space with someone who doesn't run SelfMCP: they paste one line into *their* AI and get only that space.

7/
Open source (AGPL-3.0), Python + Docker, runs on a $5 VPS or locally.

Honest status: alpha. Built and tested, no release yet.

⭐ if you want the release: github.com/AlexZai007/selfmcp

Tag in replies, not in tweet 1: @AnthropicAI @claudeai @OpenAIDevs (only if relevant), #MCP #ClaudeCode #selfhosted
