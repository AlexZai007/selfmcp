# Fresh install on a VPS

For the owner: wipe a server, install SelfMCP on it from this laptop and move your
notes, CLAUDE.md, skills, MCP servers and secrets there. Cloud mode, ADR 0103.

The server gets the **latest signed release** (ADR 0106): the installer reads the release
feed (`oci://ghcr.io/alexzai007/selfmcp-feed`, channel `alpha`), checks its signature
with the release key shipped inside the installer, refuses an expired one, and the server
pulls every image by digest from GHCR. Nothing is built on the laptop; Docker on the
laptop is not needed. The updater on the server starts on the same feed at that release,
and the connector runtime (runners, egress proxy) is on.

Placeholders: `203.0.113.10` = your server's IP, `~/.ssh/my_key` = the SSH key your
provider knows (if you use one).

## 0. Before you start (2 min)

- Optional, report only: `uv run selfmcp-install dry-run --out build/dryrun.md` shows
  what would move (counts and names, no values, nothing changed).
- Optional, check the release the server will get (reads and verifies it, changes
  nothing): `uv run python -m selfmcp_installer.provision release`.
- Close nothing yet; the wizard tells you when an app must be closed.

## 1. Rebuild the server (Hetzner console, 3 min)

Server > Rebuild > **Ubuntu 24.04** (26.04 also works) > Rebuild. Either note the new
root password from the e-mail, or have your SSH key in the project (then no password is
set). The server's key changes, so the first run needs `--reset-host-key` (below).

## 2. The one command (the wizard opens; images download on the server, 3-5 min)

From this checkout:

```sh
make vps-install-release VPS_HOST=203.0.113.10 VPS_FLAGS=--reset-host-key
# with a provider SSH key instead of a password:
make vps-install-release VPS_HOST=203.0.113.10 VPS_SSH_KEY=~/.ssh/my_key VPS_FLAGS=--reset-host-key
```

Or by hand, with questions instead of flags (ADR 0107): run `uv run selfmcp-install` in
a terminal. It asks where SelfMCP should run, then the server address, SSH user and port,
the SSH password (hidden) or a key from `~/.ssh`, and an optional domain, shows a summary
and starts the same install:

```text
Step 1 of 3 - Where should SelfMCP run?
  1) On a server I connect to over SSH  (recommended: works on every device, phone included)
  2) On THIS machine as the server  (you are on your VPS now; installs right here, no SSH needed)
  3) Only on this computer  (Docker Desktop; your phone cannot reach it)
Choose 1, 2 or 3 (1):
```

(Reset the server key first when the server was rebuilt: `uv run selfmcp-install start
--host 203.0.113.10 --reset-host-key` skips the questions.)

Or by an AI agent, the README way (no checkout needed; works once the repository is
public, see "Blocking" below):

```sh
~/.local/bin/uvx --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" \
  selfmcp-install start --host 203.0.113.10 --user root --reset-host-key
```

Progress in a terminal: `uv run selfmcp-install status --wait 480`. If the window
closes: `uv run selfmcp-install resume` (it keeps the same options). Another feed or
channel: `--release-feed oci://...` / `--release-channel stable` (make: `VPS_FEED`,
`VPS_CHANNEL`).

If the release cannot be read, the installer stops **before touching the server**:

| It says | Meaning | What to do |
|---|---|---|
| `NEEDS_USER: this computer cannot read the SelfMCP release list ...` | no internet, a sandbox without network, GHCR down, or the feed is not public | fix the network (approve network access for the agent), then `selfmcp-install resume` |
| `FAILED: ... was refused: the release is not signed by the SelfMCP release key` | the feed holds something not signed by the project key | stop; do not install; check the feed (`make release` / `tools/release-local.sh`) |
| `FAILED: ... has expired signatures` | the release metadata was not re-signed for 14 days | re-sign and republish the feed (see "Blocking"), then resume |

### On the server itself (no laptop in the loop)

Log in to the server (`ssh root@203.0.113.10`), then:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
~/.local/bin/uvx --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" \
  selfmcp-install          # choose 2) On THIS machine as the server
# or without questions: ... selfmcp-install start --here
```

- It checks the server first: Linux, root, Docker (installed if missing), the public IP
  (on a provider that gives the server a private address, type the public one or pass
  `--public-ip`), and that your login has an SSH key. Password SSH is switched off by the
  install, so with no key it asks you to paste your computer's public key
  (`cat ~/.ssh/id_ed25519.pub`; flag `--owner-key`).
- The installer window runs on the server. It prints two things to do **on your
  computer**: `ssh -N -L <port>:127.0.0.1:<port> root@203.0.113.10` (keep it open) and a
  link to open in your browser. Lost it or the link expired: `selfmcp-install resume` on
  the server prints a fresh one.
- Moving notes, CLAUDE.md, skills and MCP servers is not part of this install (they are
  on your computer). Afterwards run the installer on your computer with `--host
  203.0.113.10 --ssh-key ~/.ssh/my_key` (the key you log in with) for that, or add them
  in the panel.
- Inside the server the installer cannot see your provider's firewall: if the
  certificate step fails, open ports 80 and 443 there and run `selfmcp-install resume`.

### From source instead (images built on this laptop)

The previous path stays for testing unreleased code: `make vps-install VPS_HOST=...`
builds the images for the server's CPU (`VPS_PLATFORM=linux/arm64` for ARM), uploads them
as archives (15-30 min the first time) and starts the same wizard. Such a server has no
release on its updater; adopt it later with `selfmcp-updater init --running`
(docs/RELEASING.md).

### Blocking for the README one-liner (owner)

- **The repository is private**: `uvx --from git+https://github.com/...` needs it public
  (or a git login on that machine). Until then use `make vps-install-release` from this
  checkout.
- **PyPI is not set up**: `uvx --from selfmcp-installer==<version>` does not work yet;
  the README uses the git URL instead (needs `git`; on a fresh Mac the first `git` call
  installs the Command Line Tools). Steps to enable PyPI: docs/RELEASING.md "PyPI".
- The release metadata expires 14 days after it was signed (v0.1.0-beta.1: 2026-12-20).
  With Actions blocked, nothing re-signs it weekly (`resign.yml`): before then publish a
  new release with `tools/release-local.sh`, or re-sign (`tools/release.py resign`) and
  push the feed image again by hand; otherwise new installs stop with "expired" (servers
  already installed keep running and show "updates frozen").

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

It runs step 2 (the wizard, from the signed release), waits for `DONE`, then
`make cloud-install CLOUD_RELEASE=1`: the control plane, front proxy and collector come
from the same verified release, and `release.env` (what every tenant runs) holds its
digests, so tenants pull published images (`CLOUD_RELEASE=build` keeps the old
build-and-upload path). The front
proxy takes 80/443, your stack keeps its data and its URL (as an alias), and a one-time
console setup link is printed. Testers' stacks are not part of a wipe: archive them first
(console → Delete moves them to the trash folder; copy that folder off the server).
Operating the host: `docs/CLOUD.md`.
