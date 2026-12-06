# Fresh install on a VPS (from a source checkout)

For the owner: wipe a server, install SelfMCP on it from this laptop and move your
notes, CLAUDE.md, skills, MCP servers and secrets there. Cloud mode, ADR 0103. Until
releases publish images, the images are built here and uploaded (`make vps-install`).

Placeholders: `203.0.113.10` = your server's IP, `~/.ssh/my_key` = the SSH key your
provider knows (if you use one).

## 0. Before you start (5 min)

- Docker Desktop is running and has at least 10 GB free (`docker system df`).
- Optional, report only: `uv run selfmcp-install dry-run --out build/dryrun.md` shows
  what would move (counts and names, no values, nothing changed).
- Close nothing yet; the wizard tells you when an app must be closed.

## 1. Rebuild the server (Hetzner console, 3 min)

Server > Rebuild > **Ubuntu 24.04** > Rebuild. Either note the new root password from
the e-mail, or have your SSH key in the project (then no password is set). The server's
key changes, so the first run needs `--reset-host-key` (below).

## 2. The one command (images 15-30 min the first time, then the wizard)

```sh
make vps-install VPS_HOST=203.0.113.10 VPS_FLAGS=--reset-host-key
# with a provider SSH key instead of a password:
make vps-install VPS_HOST=203.0.113.10 VPS_SSH_KEY=~/.ssh/my_key VPS_FLAGS=--reset-host-key
```

It builds the images for the server's CPU (`VPS_PLATFORM=linux/arm64` for an ARM
server), saves them under `build/fresh-install/`, starts the installer in the background
and opens the wizard in your browser. Progress in a terminal:
`uv run selfmcp-install status --wait 480`. If the window closes:
`uv run selfmcp-install resume` (it keeps the same options).

## 3. What the wizard asks, in order

| Step | It asks | Time |
|---|---|---|
| Server key | compare the fingerprint, then the root password (if no key) | 1 min |
| Provisioning | nothing; if ports 80/443 are closed it says which to open | 5-10 min |
| Owner | password, authenticator code, recovery phrase (re-type 3 words), statistics, backup target (or "no backups") | 5 min |
| What moves | Claude Code memory: keep on this computer (default) or move; iCloud files not on disk: download first (default) or skip | 1-5 min |
| Secrets review | one screen with counts; "Accept the suggestions" is the default | 1 min |
| Placement | per MCP: move to the server or keep on this computer (defaults shown with the reason) | 1 min |
| Sign-in | owner password + a fresh authenticator code (for the upload) | 1 min |
| Upload | nothing; notes, skills and MCPs go up; each MCP is installed on the server | 2-10 min |
| AI apps | per app (Claude Code, Claude Desktop/claude.ai, Cursor, Codex, OpenCode): if `self` already points at the old server, "Point self at the new server"; sign in; ask "Call the self status tool" | 2 min per app |
| Cleanup | optional: move uploaded local copies to the Trash (off by default) | 1 min |
| MCP servers | which ones run now, which need a sign-in in the panel | 1 min |
| Recovery kit | save the PDF, tick "saved" | 1 min |
| Summary | what moved, what stayed, backups, how to undo (also `~/.selfmcp/summary.md`) | - |

## 4. Check that it worked (5 min)

- `uv run selfmcp-install status` prints `DONE`.
- Open the panel link from the summary; your notes and MCP servers are listed.
- In Claude Code, a new chat: "Call the self status tool", then ask for a note by name.
- `~/.selfmcp/summary.md`: anything under "Open the panel to finish" needs a sign-in
  there (for example an MCP that uses OAuth).

## 5. Undo

- AI apps back to how they were: `uv run selfmcp-install rollback-clients` (puts every
  moved MCP entry back and removes `self`; restores an older `self` it replaced).
- By hand: each `~/.selfmcp/backups/<time>/<app>-<n>.orig` is the config file exactly as
  it was; `<app>-<n>.full.json` names where it lives (`config_path`).
- Files moved by the cleanup step are in the Trash.
- Nothing on this computer was deleted. When you are satisfied, delete
  `~/.selfmcp/backups/` yourself: the full copies hold the same secrets your configs held.

## 6. The same server as a SelfMCP Cloud host (optional, ADR 0104)

To get the same layout as before a wipe (cloud host + your stack as a tenant + testers'
stacks), use one command instead of step 2, with your domain's `A @` and `A *` pointing
at the server:

```sh
make vps-install-cloud VPS_HOST=203.0.113.10 VPS_FLAGS=--reset-host-key \
  CLOUD_DOMAINS=example.com CLOUD_OWNER_TENANT=me
```

It runs step 2 (the wizard), waits for `DONE`, then `make cloud-install`: the front
proxy takes 80/443, your stack keeps its data and its URL (as an alias), and a one-time
console setup link is printed. Testers' stacks are not part of a wipe: archive them first
(console → Delete moves them to the trash folder; copy that folder off the server).
Operating the host: `docs/CLOUD.md`.
