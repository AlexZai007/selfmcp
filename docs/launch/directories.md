# Directory and awesome-list entries

Not submitted. Checked 2026-12-05.

## Official MCP Registry (registry.modelcontextprotocol.io)

Needs a **published package** first (PyPI or an OCI image); the registry stores metadata only.
A self-hosted server with no fixed URL fits as a package, not as `remotes`.

- PyPI: the package README (the long description on PyPI) must contain
  `<!-- mcp-name: io.github.alexzai007/selfmcp -->` (a space, newline or `-->` right after the name).
- OCI: label `io.modelcontextprotocol.server.name="io.github.alexzai007/selfmcp"` on the image.

```sh
brew install mcp-publisher
mcp-publisher init            # then edit server.json, see below
mcp-publisher login github
mcp-publisher publish
```

`server.json` sketch (fill the version and the package that actually exists):

```json
{
  "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
  "name": "io.github.alexzai007/selfmcp",
  "title": "SelfMCP",
  "description": "An exosuit for any AI: one self-hosted MCP hub with your notes, skills, MCP servers, vault and messengers.",
  "repository": { "url": "https://github.com/AlexZai007/selfmcp", "source": "github" },
  "version": "0.1.0",
  "packages": [
    { "registryType": "pypi", "identifier": "selfmcp-installer", "version": "0.1.0",
      "transport": { "type": "stdio" } }
  ]
}
```

Check the current schema URL that `mcp-publisher init` writes; and whether a package that
installs a hub (rather than being the MCP itself) is accepted. If not, the OCI app image is the
better entry.

## Glama (glama.ai/mcp/servers)

Sign in with GitHub (needs write access to the repo) → Add Server → Claim. Listings show up only
after a reproducible Docker build succeeds; the score is 70 % tool description quality,
30 % server coherence. Root file:

```json
{ "$schema": "https://glama.ai/mcp/schemas/server.json", "maintainers": ["AlexZai007"] }
```

Risk: SelfMCP needs Postgres and vaultd, so Glama's single-container build may not start it.
Check what its build runs before claiming; a failed build means no listing and no badge.

## punkpeye/awesome-mcp-servers (the big one)

Requires a Glama listing first (the badge link is checked). Section **🔗 Aggregators**,
alphabetical. Legend: 🐍 Python, 🏠 local / self-hosted, 🍎 🪟 🐧 OS.

```markdown
- [AlexZai007/selfmcp](https://github.com/AlexZai007/selfmcp) [![AlexZai007/selfmcp MCP server](https://glama.ai/mcp/servers/AlexZai007/selfmcp/badges/score.svg)](https://glama.ai/mcp/servers/AlexZai007/selfmcp) 🐍 🏠 🍎 🪟 🐧 - Self-hosted hub: one remote MCP for Claude Code, claude.ai and Codex with your notes, skills, every upstream MCP (containerised npm/PyPI/Docker), a vault the AI uses without seeing values, Telegram and mail, per-device access.
```

PR title: `Add SelfMCP (self-hosted MCP hub)`. Thousands of open PRs; expect weeks.
Use the exact badge URL Glama shows on the server page.

## wong2/awesome-mcp-servers → mcpservers.org

No PRs; form at https://mcpservers.org/submit. Free review ~2 weeks ($39 for ~24 h, optional).

| Field | Value |
|---|---|
| Name | SelfMCP |
| Category | Development (or Other) |
| Description | One self-hosted MCP server for every AI client: your notes, skills, all your MCP servers, a password vault and Telegram/mail, with per-device access rules. Open source (AGPL-3.0). |
| Link | https://github.com/AlexZai007/selfmcp |
| Remote | yes (Streamable HTTP; self-hosted) |

## mcp.so

The form is paid now ($39). Free path: a comment in
https://github.com/chatmcp/mcp-directory/issues/1

```
**SelfMCP** - https://github.com/AlexZai007/selfmcp
An exosuit for any AI: one self-hosted remote MCP server for Claude Code, claude.ai and Codex
with your notes (Markdown + git), skills, every upstream MCP (npm/PyPI/Docker in containers),
a vault the AI uses without seeing values, Telegram and IMAP mail, per-device access. Python, AGPL-3.0.
```

## PulseMCP

Submissions closed; it imports from the official registry. Nothing to do beyond the registry.

## Smithery, appcypher/awesome-mcp-servers

Smithery stopped hosting and self-serve publishing on 2026-10-31 (now a curated directory under
Arcade). appcypher's list is archived. Skip both.

## awesome-selfhosted (later)

Rule: first **tagged release** more than 4 months ago, working install docs, SPDX licence.
Machine- or LLM-generated contributions are banned, so the owner writes this PR himself.
Earliest: about 4 months after `v0.1.0`. File `software/selfmcp.yml` in
awesome-selfhosted-data: `name`, `website_url`, `source_code_url`, `description` (≤ 250 chars,
without the words open-source / free / self-hosted), `licenses: [AGPL-3.0]`,
`platforms: [Python, Docker]`, `tags` (existing tags only, each needs ≥ 3 projects).

## Anthropic "Submit your build"

Form: https://form.typeform.com/to/VIUAjxNi (terms: support.claude.com article 15485501).
Low chance, large reach if picked.
