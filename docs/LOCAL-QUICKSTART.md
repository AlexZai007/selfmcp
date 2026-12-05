# Live use on your own laptop (macOS)

Three ways to try SelfMCP on your own Mac, from safest to fullest. Commands run from a
checkout of this repository with [uv](https://docs.astral.sh/uv/) and Docker Desktop.
Nothing here needs a password on the command line.

## 0. See what an install would do (report only)

```sh
uv run selfmcp-install dry-run --out build/laptop-dryrun/report.md
```

Scans your home folder like the installer would (Obsidian vaults, CLAUDE.md, skills,
memory, MCP entries of Claude Code / Claude Desktop / Cursor / Codex), runs the secret
filter and the MCP keep-or-move suggestion in memory, and writes **counts, names and
suggested choices only** (ADR 0094). No upload, no server, no `~/.selfmcp`, nothing moved
to the Trash, no client config changed, no secret value or note text in the report.
`build/` is git-ignored. Read the report before steps 1-2.

## 1. Local mode with your data: `start --local`

The whole installer, but the server is Docker Desktop on this Mac
(`http://127.0.0.1:<port>/mcp`, default port 8765, ARCH §1.3).

```sh
docker build -f deploy/images/app.Dockerfile -t selfmcp-app:local .
docker build -f packages/vaultd/Dockerfile -t selfmcp-vaultd:local .
uv run selfmcp-install start --local --app-image selfmcp-app:local \
  --vaultd-image selfmcp-vaultd:local
uv run selfmcp-install status --wait 480   # repeat until DONE or NEEDS_USER
```

What it does (13 phases, the wizard opens in your browser): Docker preflight (>= 1.8 GB
for Docker, >= 5 GB free), compose project `selfmcp` with vaultd, owner (password +
two-factor code), **scan -> filter review -> upload of notes, skills and profile**
(ticked secrets go to the vault, the text keeps a vault reference), the keep-or-move form
per MCP, then Claude Code / Cursor / Codex get a `self` entry and the moved entries are
removed (a backup is kept in `~/.selfmcp/backups/`). Cleanup asks per group and only
moves local copies to the macOS Trash; answer "keep" to leave everything in place.

Undo the AI-app changes: `uv run selfmcp-install rollback-clients`. Stop the stack:
`docker compose -p selfmcp down` (data volumes are kept).

Stack only, no migration of your data: `make local-up LOCAL_PORT=<free port>` then
`make local-token` and add it to Claude Code as in step 2 (pick a port no other stack
uses; `make local-down` stops it and keeps the data).

## 2. Connect Claude Code to the test VPS instead

The disposable test VPS from ADR 0086 runs the full stack with a public Let's Encrypt
certificate for `<ip-dashed>.sslip.io`. Its address, the test owner and a static token
live only in git-ignored files written by `make realvps-install`:
`build/realvps/owner.txt` (`mcp:`, `panel:`, password, `totp_uri`, recovery phrase;
mode 0600) and `build/realvps/token.txt` (compact mode, 30 days).

OAuth (preferred, nothing secret in the Claude Code config):

```sh
claude mcp add --transport http --scope user self "$(awk '/^mcp: /{print $2}' build/realvps/owner.txt)"
```

Then in Claude Code run `/mcp`, pick `self`, Authenticate: the browser opens the server's
sign-in; use the password from `owner.txt` and a code from an authenticator app that
scanned `totp_uri`. Pick this device in the device list.

Static token (quick check; the token ends up in `~/.claude.json` in plain text):

```sh
claude mcp add --transport http --scope user self "$(awk '/^mcp: /{print $2}' build/realvps/owner.txt)" \
  --header "Authorization: Bearer $(cat build/realvps/token.txt)"
```

Check: ask Claude Code "what can self do?" -> it calls `overview`. Panel:
the `panel:` URL from `owner.txt`. Remove later: `claude mcp remove --scope user self`.

Known limits: real-client acceptance of the certificate and OAuth flow is exactly what
PLAN B2 still has to prove; report anything that fails. The test owner is not your real
account and the VPS is disposable: do not move real notes or secrets there.
