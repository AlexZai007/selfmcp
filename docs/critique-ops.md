# Critique: installer, cross-platform, operations

Reviewer role: installer / cross-platform / ops critic. Inputs: `REQUIREMENTS.md`, `ARCHITECTURE.md` (draft v1, 2026-12-02).
Constraint from the product owner: **Windows stays in the alpha.** Nothing below proposes dropping it; items narrow it to something shippable.

Severity: **blocker** = alpha cannot pass its own acceptance test; **major** = real users will hit it in the first week; **minor** = fix when touched.

Facts checked for this review (2026-12-02):
- `sslip.io` is **not** on the Public Suffix List (checked the live `public_suffix_list.dat`). So for Let's Encrypt every `*.sslip.io` host shares one "registered domain" bucket of 50 new certs / 7 days across all users worldwide, unless LE granted sslip.io an override (the sslip.io README thanks LE for "bumping our rate limits many, many times", so an override exists today but is not a contract). Failed validations: 5 per hostname per account per hour, no overrides. ([LE rate limits](https://letsencrypt.org/docs/rate-limits/), [failed validation limit](https://letsencrypt.org/docs/failed-validation-limit/), [sslip.io repo](https://github.com/cunnie/sslip.io))
- Let's Encrypt **IP address certificates are GA since 2026-01-15**, short-lived profile only (~160 h), rate-limited per IP, not per shared domain. ([LE announcement](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability))
- Codex on Windows runs commands in a native sandbox that **blocks outbound network unless approved**; the elevated/unelevated modes differ in isolation. ([Codex Windows sandbox](https://developers.openai.com/codex/windows))
- `kind` runs systemd + containerd in privileged containers on Docker Desktop for Mac — the precedent that the fake-VPS approach is feasible, with the caveats in item 21.

---

## A. One-line install from an AI agent

### 1. The installer is a long-running interactive process; agent shell tools are not
- **Problem.** §11.1 assumes the agent runs `uvx … selfmcp-install` and "relays prompts". Claude Code's Bash tool times out at 2 min by default, 10 min max; Codex has similar per-command limits. Phase 3 alone (`apt-get upgrade` + Docker install + `compose pull` of ~6 images on a fresh VPS) is 5–15 min; phases 4–10 wait on a human in a browser for an unbounded time.
- **Failure.** Agent's tool call times out at minute 10 during `docker compose pull`; the process is killed (or orphaned with a dead stdout pipe); the agent retries from scratch, re-runs phase 3 on a half-provisioned box, or tells the user "install failed".
- **Severity.** blocker.
- **Fix.** Split the CLI into `selfmcp-install start …` (spawns a detached background process, writes `~/.selfmcp/install.log` + `install-state.json`, prints the wizard URL, returns in < 5 s), `selfmcp-install status [--wait 480]` (blocks at most N seconds, prints new progress lines and the current "waiting for user in wizard" state), and `selfmcp-install resume`. README "For AI agents" section tells the agent to loop on `status --wait 480` until `DONE` or `NEEDS_USER: <plain-English instruction>`. All human input goes to the wizard; nothing ever reads stdin after `start`.

### 2. `uvx --from git+https://…` requires a `git` binary
- **Problem.** uv resolves git sources with the system `git`. Fresh Windows without Git for Windows (common for Codex users) → hard error. Fresh macOS without Xcode Command Line Tools → `/usr/bin/git` is a stub that pops a GUI install dialog and blocks.
- **Failure.** Step 2 of the README fails on exactly the non-technical user the product targets; the agent starts "fixing" it by installing Xcode CLT (multi-GB) or Git.
- **Severity.** blocker.
- **Fix.** Publish the installer to PyPI (`uvx selfmcp-install@0.1.0 start …`) or as a wheel attached to the GitHub release (`uvx --from https://github.com/<org>/selfmcp/releases/download/v0.1.0/selfmcp_installer-0.1.0-py3-none-any.whl …`). No git required, version pinned, and release signing (minisign) can cover the wheel too.

### 3. `uv` bootstrap and PATH in the same agent session
- **Problem.** The uv install scripts put `uv` into `~/.local/bin` (macOS) / `%USERPROFILE%\.local\bin` (Windows) and edit shell profiles; the agent's already-running shell does not pick that up.
- **Failure.** Agent installs uv, next command `uvx …` → "command not found", agent loops or tries `pip install uv` into whatever Python it finds (Windows Store stub `python.exe` opens the Store).
- **Severity.** major.
- **Fix.** README gives the absolute path for the first call (`~/.local/bin/uvx` / `$env:USERPROFILE\.local\bin\uvx.exe`) and says "do not use pip or system Python". Installer preflight prints the exact path it was run from.

### 4. Which shell runs on Windows is not PowerShell by default for Claude Code
- **Problem.** §11.8 assumes PowerShell. Claude Code on Windows executes its Bash tool through Git Bash (it requires Git for Windows); Codex uses PowerShell inside its sandbox. The README must work in both, and the uv bootstrap line differs per shell.
- **Failure.** Agent in Git Bash pastes `powershell -ExecutionPolicy ByPass -c "irm … | iex"` — works sometimes, fails under constrained language mode / corporate ExecutionPolicy GPO; agent in PowerShell pastes `curl … | sh` → `curl` is an alias to `Invoke-WebRequest` in PS 5.1, `sh` not found.
- **Severity.** major.
- **Fix.** README section has three labelled blocks: "macOS / Linux shell", "Windows — Git Bash (Claude Code)", "Windows — PowerShell (Codex)". After uv exists, the one command is identical in all shells (no `#`, `&`, `$` in it — use a wheel URL or PyPI, see 2). Narrow alpha Windows support to **Windows 11 x64** (Windows 10 is out of support since 2025-10-14; arm64 adds an untestable wheel matrix: onnxruntime/rapidocr/pillow-heif). State "arm64 Windows: best effort" in README.

### 5. Codex sandbox blocks the installer's network and home-directory reads
- **Problem.** Codex's Windows sandbox (and macOS seatbelt) blocks outbound network unless approved, and restricts writes outside the workspace. The installer needs SSH to the VPS, HTTPS to GitHub/PyPI, reads of `%APPDATA%`, writes to `%USERPROFILE%\.selfmcp`, `~/.codex/config.toml`, and Recycle Bin moves.
- **Failure.** `start` succeeds, the detached child gets `connection refused`/`access denied`; or the user approves "this command" once but the background process is a different command line.
- **Severity.** major.
- **Fix.** README instructs Codex to run the install command with full access ("request escalated / full-access permission for this one command") and explains why in one sentence; preflight detects sandboxing (cannot open TCP to the VPS:22, cannot write `%USERPROFILE%\.selfmcp`) and prints `NEEDS_USER: approve network and file access for this command, then run resume`. Test this on a real Codex install in the M0 verify list.

### 6. The SSH password in the one line ends up in the AI provider's transcript — and the design leans on it
- **Problem.** REQUIREMENTS mandates the password in the line. `--password-stdin` (§11.1) does not help: the agent will write `echo '<pwd>' | …` into its tool call, which is logged by the client and the provider anyway.
- **Failure.** Password is persisted in `~/.claude/projects/*/*.jsonl` and Codex session logs on the user's disk, plus provider logs. If hardening fails midway (item 10), root+password stays enabled on a public IP with the password sitting in plaintext transcripts.
- **Severity.** major.
- **Fix.** Accept the password in the line (REQ), but: (a) installer also accepts *no* password and asks for it in the wizard — README recommends that path; (b) when given via argv/stdin, the installer's first action after key install is to disable password login and **`passwd -l root`** for password use, then prints "the password you pasted is now useless"; (c) never echo it; (d) the migration scanner must not import the Claude Code / Codex session transcripts (they now contain the password) — add `~/.claude/projects/*/*.jsonl` and Codex sessions to a hard exclude list.

### 7. macOS privacy prompts (TCC) during scanning
- **Problem.** The scanner reads `~/Desktop`, `~/Documents`, `~/Downloads`, `~/Library/Mobile Documents` (iCloud). macOS gates these per app; the requesting app is the terminal / Claude desktop app hosting the agent. Prompts appear mid-scan, or reads fail with `EPERM` if previously denied.
- **Failure.** Scan silently finds "0 vaults" or crashes with PermissionError; user sees four system dialogs while the agent says "scanning…".
- **Severity.** major.
- **Fix.** Scanner treats `PermissionError` as a finding ("no access to Documents — grant in System Settings → Privacy → Files and Folders, then click Rescan"), never as fatal. Wizard warns before the scan that macOS will ask. Obsidian registry (`obsidian.json`) first, folder walk only on explicit "find more vaults".

### 8. The installer pulls heavy ML wheels onto the user's laptop
- **Problem.** `rapidocr-onnxruntime` (+ onnxruntime + opencv) and `detect-secrets` are installer deps: ~150–250 MB download, Python-version-capped wheels, the most likely thing to break on Windows arm64 / new Python.
- **Failure.** `uvx` resolution fails or takes minutes on a slow link; the whole install is blocked by an optional feature (document photo detection).
- **Severity.** major.
- **Fix.** Make OCR an optional extra (`selfmcp-install[ocr]`) fetched lazily only if the scan found candidate images; default image path = filename/folder keywords + EXIF/aspect heuristics + mandatory human review of the candidate band. Core installer deps must be pure-Python or have wheels for win-x64, mac-arm64, mac-x64 on Python 3.12.

---

## B. Provisioning a fresh VPS

### 9. apt on a freshly booted Ubuntu cloud image
- **Problem.** On first boot, `cloud-init` and `unattended-upgrades` hold the dpkg lock for minutes; Ubuntu 24.04's `needrestart` prompts interactively inside `apt-get upgrade`; a kernel upgrade leaves `/var/run/reboot-required`.
- **Failure.** `E: Could not get lock /var/lib/dpkg/lock-frontend` → phase 3 fails on the first try for a large share of fresh VPSes; or `apt-get upgrade` hangs on a whiptail dialog over a non-tty SSH channel.
- **Severity.** blocker (it is the very first step on every install).
- **Fix.** Before apt: `cloud-init status --wait` (if present), then wait-loop on `fuser /var/lib/dpkg/lock-frontend` up to 10 min with progress. Always `DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold …`. Skip full `upgrade` in the install path (security updates come from unattended-upgrades); if reboot-required, reboot once at the end of phase 3 and reconnect (state machine step).

### 10. sshd drop-in ordering on Ubuntu cloud images
- **Problem.** sshd uses the **first** value obtained for each keyword, and `Include /etc/ssh/sshd_config.d/*.conf` is at the top of the main file. Many cloud images ship `50-cloud-init.conf` with `PasswordAuthentication yes`. A drop-in named e.g. `60-selfmcp.conf` is silently ignored for that keyword. Also Ubuntu 24.04 uses socket-activated `ssh.socket`.
- **Failure.** Installer reports "hardened", `sshd -t` passes, password login still works on a public IP whose password is in the AI transcript (item 6).
- **Severity.** blocker (security claim is false).
- **Fix.** Write `/etc/ssh/sshd_config.d/00-selfmcp.conf`; after reload, **verify the effective config** with `sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin) '` and, from the installer, attempt a password auth and assert it is rejected. Restart via `systemctl restart ssh` (works with socket activation). Keep the 2-minute auto-revert timer.

### 11. Provider firewalls and port 80 reachability before ACME
- **Problem.** Many providers have a cloud firewall/security group outside the VM (Hetzner Cloud Firewall, AWS SG, Oracle VCN) closed on 80/443 by default. `ufw allow` inside the VM does nothing about it. Caddy will then burn ACME attempts.
- **Failure.** HTTP-01 fails 5 times in an hour → the LE failed-validation limit locks that hostname for an hour (no overrides); the user gets a Caddy log line, not an explanation.
- **Severity.** major.
- **Fix.** Before starting Caddy, the installer starts a throwaway HTTP responder on the VPS (port 80 and 443 raw TCP) and probes it **from the user's laptop** (which is outside the provider network). Fail with `NEEDS_USER: open ports 80 and 443 in your provider's firewall panel` and provider-specific links for the top 5 providers. Run the first issuance against the **LE staging** directory, then switch to production only after staging succeeds.

### 12. Hostname strategy: sslip.io is a shared rate-limit bucket and a single point of failure
- **Problem.** Verified: sslip.io is not on the PSL, so all sslip.io users share one LE "registered domain" bucket (50 new certs / week) unless LE's override for sslip.io holds. R5 says "fallback ZeroSSL"; Caddy's ZeroSSL issuer behaviour has changed across 2.x versions (*verify whether it still needs an email/EAB or API key at the pinned Caddy version*). Also sslip.io is a free DNS service run by individuals: if it is down, every MCP client of every SelfMCP server stops resolving. `deploy_site` subdomains (`<name>.<host>`) multiply issuance.
- **Failure.** Launch week with a Hacker News post: hundreds of installs hit `too many certificates already issued for "sslip.io"`; or sslip.io DNS outage → claude.ai connector shows "server unreachable" for everyone.
- **Severity.** major.
- **Fix.** Ordered strategy: (1) own domain if given; (2) `<ip>.sslip.io` via LE; (3) on rate-limit or DNS failure, **LE IP-address certificate** (GA since 2026-01-15, short-lived profile, per-IP limit) served at `https://<ip>/mcp` — *verify in M0 that claude.ai, Claude Code and Codex accept an IP-SAN certificate and that Caddy at the pinned version requests the `shortlived` profile for IP identifiers*. Store the chosen canonical URL; changing it later breaks OAuth `resource` binding, so the panel needs a "change hostname" flow that re-issues client configs. Drop wildcard/subdomain deploys from alpha (item 26).

### 13. Image registries and supply path
- **Problem.** Compose pulls `pgvector/pgvector`, `caddy` from Docker Hub (anonymous pull limits per IP, shared on NAT'd provider ranges) plus GHCR. Docker's apt repo and Docker Hub are intermittently unavailable from some regions/providers.
- **Failure.** `toomanyrequests` on `compose pull` during install or during an auto-update at 03:00, health gate fails, rollback, repeat daily.
- **Severity.** minor (major for users in restricted regions).
- **Fix.** Mirror every third-party image into the project's GHCR namespace at release time, referenced by digest; Docker Engine install falls back to Ubuntu's `docker.io` package if `download.docker.com` is unreachable.

### 14. Idempotency holes in the state machine
- **Problem.** State lives in `~/.selfmcp/install-state.json` on one laptop. Not covered: re-run from another machine after password auth was disabled; VPS re-imaged at the same IP (host key changed → TOFU mismatch); private key file lost.
- **Failure.** User reinstalls the VPS after a failed attempt; installer refuses ("host key changed") with an SSH-expert message; or cannot log in because password auth is off and the key is on a different laptop.
- **Severity.** major.
- **Fix.** Server-side marker `/opt/selfmcp/install-state.json` is the source of truth for what was done on the server; the local file only holds secrets and the key. Explicit flags `--ssh-key <path>`, `--reset-host-key` (wizard explains in plain words: "the server was reinstalled"). The final wizard page offers a **recovery kit** download (SSH key + recovery phrase + restic password) and the installer refuses to mark DONE until the user confirms it is saved.

---

## C. Resources on a 2 GB VPS

### 15. The RAM table omits the host and underestimates two services
- **Problem.** §1.2 counts only containers (~1.3 GB). Missing: kernel + systemd + journald + sshd + `dockerd` + `containerd` + `containerd-shim` per container (~150–250 MB total), fail2ban (Python, 40–60 MB), unattended-upgrades runs. Embedding model: `paraphrase-multilingual-MiniLM-L12-v2` has ~118M parameters (250k-token vocab embedding); fp32 ONNX is ~470 MB, not ~220 MB — the 220 MB figure only holds for a quantized export (*measure in M0*). ONNX Runtime arenas add more. Worker limit is 450 MB.
- **Failure.** Worker OOM-killed on the first `tag/embed` job after connecting a big upstream; procrastinate retries → OOM loop; Telegram listener and backups (same worker) die with it.
- **Severity.** major.
- **Fix.** M0 item: boot the real compose stack on a real 2 GB VPS and record `docker stats` + `free -m` under load (embed 300 tools, 3 runners, pg_dump). Until measured: **cut embeddings from alpha** — search = FTS (`simple`+ru+en) + trigram + pre-generated/LLM RU/EN tags, which REQUIREMENTS already treats as the language bridge. Keep the `vector` column and an `embed.py` interface so it can be turned on for ≥4 GB hosts. Move Telegram listener out of the batch worker (separate small process) so batch OOM cannot kill it.

### 16. Runners: `npx -y` / `uvx` at container start inside a 160 MB limit
- **Problem.** First start of a runner downloads and installs the npm/PyPI package inside the container. `npm install` routinely peaks at 300–600 MB RSS; the container is `read_only` with a 64 MB tmpfs home (npm cache + node_modules won't fit) and a 160 MB memory limit. "Cold start 2–6 s" is only true with a warm cache.
- **Failure.** First `call_tool` to GitHub MCP → container OOM-killed or ENOSPC on tmpfs → restart backoff → `error`. Every user hits it on the first upstream they migrate.
- **Severity.** blocker (gateway for stdio upstreams does not work).
- **Fix.** Separate **install** from **run**: on connect, orchestrator runs a one-shot install container (no read-only rootfs, 512 MB limit, writes to a per-package named volume, network on), then run containers mount that volume read-only with no package-manager network step. Do installs serially, one at a time, and never during an update. Lower the alpha cap to 2 concurrent runners on 2 GB hosts.

### 17. Update day doubles the footprint
- **Problem.** §12.1 runs `pg_dump`, `compose pull`, a one-off `app migrate` container, then `up -d` (old and new containers overlap briefly) on a box already at ~1.5 GB.
- **Failure.** OOM during migrate → partial migration → rollback path (item 18) on a half-migrated DB.
- **Severity.** major.
- **Fix.** Update sequence stops `worker` and all runners first (maintenance mode: MCP returns a retryable "updating, try again in 2 min" error), then dump, pull, migrate, start. Downtime of ~1–2 min at 04:00 is acceptable for a personal server.

---

## D. Migration correctness and safety

### 18. Deleting local copies is not gated on the data being safely elsewhere
- **Problem.** Phase 9 (Trash local copies) runs right after upload. Nothing requires (a) verification that every file arrived intact, (b) an off-box backup to exist, or (c) the new setup to actually work from the clients. With "local-only" backups (§12.2 allows it), the only copy of the user's notes is one VPS that the provider deletes on a missed payment.
- **Failure.** User trashes the Obsidian vault, empties Trash a week later; VPS disk fails or the card expires → total loss. Or a sync conflict in iCloud propagates the Trash move to phone and iPad (§11.6 only "warns").
- **Severity.** blocker (violates "never destroy data" in spirit; Trash is only as safe as the user's habit of not emptying it).
- **Fix.** Delete step is disabled until all of: per-file SHA-256 of local vs server copy match (server returns a manifest); one restic snapshot succeeded **to an off-box target** and a `restic check` of it passed; `self` answered a `notes_search` through each rewritten client. Otherwise the wizard shows "Keep (recommended until backups are set up)". In alpha, do **not** offer Trash for Obsidian vaults at all — offer it only for duplicated MCP config entries and for files whose secrets moved to the vault (item 20). See also item 19.

### 19. There is no sync story after migration
- **Problem.** Notes are copied once to the server. The user keeps using Obsidian on laptop and phone; the AI writes to the server copy. The two diverge from minute one. The alpha web viewer is read-mostly with a textarea.
- **Failure.** Day 3: user edits a note in Obsidian, the AI edits the server copy; neither sees the other; user concludes "the AI forgets things".
- **Severity.** major (product, but it decides what migration does).
- **Fix.** Pick one explicitly for alpha and say it in the wizard: **(a)** server is canonical, local vault becomes a git clone the user pulls/pushes via the Obsidian Git plugin (wizard sets up the remote + key), or **(b)** one-time import, the local vault is "archived" (kept, not edited). (a) is the only one that keeps Obsidian usable; it is one deploy key + documented plugin settings, not a sync engine. Do not build bidirectional sync in alpha.

### 20. The secret filter rewrites user content irreversibly and will produce false positives
- **Problem.** Confirmed/uncertain secrets are replaced with `«vault:<title>»` in the server copy, default for "uncertain" is "move to vault". Entropy ≥ 4.0 on ≥ 20-char tokens matches base64 image data URIs, Excalidraw/Canvas JSON, PGP blocks, UUID-heavy logs, URLs with query tokens, hashes in code blocks of unknown languages.
- **Failure.** A 2,000-note vault yields hundreds of "uncertain" items; user clicks "accept all"; dozens of notes on the server are corrupted with placeholders and hundreds of junk vault items exist; no way back except the local originals — which item 18 may have trashed.
- **Severity.** major.
- **Fix.** Skip non-Markdown text (`.canvas`, `.excalidraw.md` JSON blocks, data URIs, fenced code by default) from entropy rules; entropy-only hits are **report-only**, never auto-moved. Every replacement is recorded in a vault item `migration/redaction-map` (path, offset, original) so a "restore original text" action exists. Precision target on fixtures: ≥ 0.9 before shipping; measured in CI on `expected.yaml`.

### 21. Client config rewrite order can lock the user out of their tools
- **Problem.** §11.7 removes migrated servers, then adds `self`, then "prompts" login. If OAuth login fails (browser blocked, corporate proxy, CIMD fetch timeout), the user has lost their MCPs and has no `self`.
- **Failure.** User ends the install with zero working MCPs in Claude Code and an agent that can no longer reach anything to fix it.
- **Severity.** major.
- **Fix.** Order: add `self` → login → verify a real tool call (`status`) through that client's CLI → only then remove old entries (from the backup copy, reversibly). Provide `selfmcp-install rollback-clients` that restores `~/.selfmcp/backups/<ts>/`.

### 22. Project `.mcp.json` files are other people's files
- **Problem.** §11.4/11.7 scan and (implicitly) rewrite `.mcp.json` in every project listed in `~/.claude.json`. Those files are usually committed to shared git repositories.
- **Failure.** Installer edits a team repo's `.mcp.json`; the user commits it; teammates lose their MCP servers. Secrets "moved to vault" from a team file are now only on one person's server.
- **Severity.** major.
- **Fix.** Read-only for project-scope files: report them, never modify or trash. Rewrite only user-scope configs (`~/.claude.json` top-level `mcpServers`, `~/.codex/config.toml`, Claude Desktop, Cursor global).

### 23. Trash semantics are weaker than assumed on both OSes
- **Problem.** `send2trash` on Windows: files on network drives/removable media or over `MAX_PATH` may be deleted permanently or fail depending on Recycle Bin settings and size quota (a 300 MB vault over a small quota is deleted, not recycled — Windows prompts in GUI, silently via API flags). On macOS, iCloud Drive / OneDrive items move into the provider's own trash and sync.
- **Failure.** "Move to Trash" permanently deletes a large vault on Windows.
- **Severity.** major.
- **Fix.** Before moving, check the target volume has a Recycle Bin and the item fits the quota (`SHQueryRecycleBinW`), and refuse (keep) otherwise; never pass flags that allow permanent deletion; long paths via `\\?\`. Unit tests on `windows-latest` with a real Recycle Bin, not mocked only.

---

## E. Telegram during install

### 24. Telegram login is the most fragile step and should not block the install
- **Problem.** Needs the user's own `api_id/api_hash` from my.telegram.org (the app-creation form is notoriously flaky — generic "ERROR" with VPNs or some IP ranges), then a code, then 2FA. The wizard runs on the laptop but the session must live on the VPS. Repeated code requests trigger `FLOOD_WAIT` of hours. New sessions from datacenter IPs on fresh `api_id`s are sometimes terminated by Telegram's anti-abuse.
- **Failure.** Install stalls at phase 8 for an hour; or the session created via the laptop is then used from the VPS IP and gets killed (`AUTH_KEY_UNREGISTERED`); user blames SelfMCP.
- **Severity.** major.
- **Fix.** Make Telegram a **post-install panel step** ("Connect Telegram") offered at the end of the wizard, skippable, not a blocking phase. The Telethon client runs **on the server**; the wizard/panel only relays phone, code and 2FA to it (session never exists on the laptop). Persist `FLOOD_WAIT` deadlines and show a countdown instead of retrying. Note: the confirmation bot token must not live only in the vault, or the "vault re-locked" notification (§6.3) can't be sent — store the bot token with the server key like TOTP.

---

## F. Updates and backups

### 25. Auto-update rollback restores the DB but not everything else, and loses writes
- **Problem.** Rollback = `pg_restore --clean` from the pre-update dump. Anything written between snapshot and rollback (tool-call logs, outbox drafts approved in that window, OAuth refresh-token rotations) is lost — a rotated refresh token that was handed to claude.ai is no longer in the DB, so the client is logged out ("reuse ⇒ revoke family" logic may even revoke). `/data` files changed by the new version (notes repo layout, vault blob format, skills) are not snapshotted.
- **Failure.** Failed update at 04:00 → rollback → owner wakes up with claude.ai and Claude Code asking to re-login, and an approved message that was "sent" but the DB says pending → sent twice after re-approval.
- **Severity.** major.
- **Fix.** Maintenance mode during update (item 17) so there are no writes between snapshot and rollback. Rule for alpha: migrations must be **expand-only** (additive) so the previous version runs on the new schema; rollback = redeploy previous digests **without** restoring the DB in the common case, `pg_restore` only if the migration itself failed. New versions may not rewrite `/data` formats in alpha. Health gate also runs one OAuth refresh with a test client.

### 26. Daily auto-update by default is the wrong default for an alpha
- **Problem.** Alpha releases are the least stable; the user's only "exosuit" server updates itself nightly with no human watching, using a self-updating updater that holds docker.sock.
- **Failure.** A bad release passes the smoke test but breaks Telegram or the vault for every alpha user the same night.
- **Severity.** major.
- **Fix.** Alpha: auto-update **notify-only** by default ("v0.1.3 available — Update now" button + `selfmcp update` CLI) with the same snapshot/health/rollback machinery; auto-apply opt-in. Updater never updates itself automatically in alpha (manual `selfmcp update --self`).

### 27. Restore is untested and backups default to nothing useful
- **Problem.** `restic` targets are optional; "local-only" is allowed. `selfmcp-install restore` provisions a new VPS but is not in the test matrix.
- **Failure.** First real restore happens after a provider incident and fails (wrong restic password source, vault rewrap, hostname changed → OAuth resource mismatch).
- **Severity.** major.
- **Fix.** Wizard requires choosing an off-box target (S3-compatible or SFTP; a 2-minute Backblaze B2 / Cloudflare R2 walkthrough) or explicitly ticking "I accept that I have no backups" (which also keeps the delete step disabled, item 18). E2E test: install → write notes/vault items → backup → destroy fakevps → `restore` to a fresh fakevps → assert contents and that the vault unlocks with the master password and with the recovery phrase.

---

## G. Test environment on a Mac with Docker Desktop

### 28. Fake VPS: feasible, but the recipe in §15.1 needs changes
- **Problem.** (a) Docker-in-Docker with `/var/lib/docker` on the container's overlayfs: inner dockerd falls back to `vfs` or fails (overlay-on-overlay). (b) `--cgroupns=host` + rw `/sys/fs/cgroup` lets the inner systemd manage the Docker Desktop VM's cgroup tree — fragile and known to break other containers. (c) `fallocate`/`swapon` don't work in a container; (d) `timedatectl set-ntp` on a privileged container changes the Docker Desktop VM clock; (e) on Apple Silicon the fake VPS is arm64, so release images must be multi-arch from day one (already planned); (f) Docker Desktop's default VM memory (often 2–4 GB) must hold the fake VPS plus its nested stack plus pebble.
- **Failure.** Install e2e fails on every dev Mac for environment reasons, devs add `SKIP_*` flags until the test proves nothing.
- **Severity.** major.
- **Fix.** Follow the `kind` recipe: `--privileged`, **private** cgroup namespace (the default), `--tmpfs /run --tmpfs /run/lock`, a named volume for `/var/lib/docker`, `--memory 2g` on the fake VPS container itself so the RAM budget is tested. One explicit `SELFMCP_ENV=fakevps` capability probe in the provisioner that skips exactly: swapfile, NTP, reboot (simulated by `systemctl restart` of services). Every skip is logged and asserted absent in production. Document "Docker Desktop: give the VM ≥ 6 GB" in CONTRIBUTING. Make the fake VPS a **first deliverable (M0)**, not M5 — every later milestone needs it.

### 29. Windows-native e2e cannot use GitHub's Windows runners against a local container
- **Problem.** `windows-latest` runners cannot run Linux containers. §15.3 leaves it "decide in M5".
- **Failure.** Windows is "first-class" in the requirements and the alpha acceptance, but no automated end-to-end run ever touches real Windows APIs together with a real server.
- **Severity.** major (Windows is in alpha scope per owner).
- **Fix.** Decide now: nightly job creates a throwaway cloud VM (cheapest 2 GB Ubuntu 24.04, destroyed after), the `windows-latest` job runs the real installer against it with the Windows fixture home (via env map) and then a real Recycle Bin trash test on fixture copies. The same throwaway VM job covers real LE staging + sslip.io once a week. Manual Windows 11 VM pass with Claude Code (Git Bash) **and** Codex (PowerShell sandbox) remains a release gate.

---

## H. Scope: what to cut or stub so the alpha ships

### 30. The alpha is ~8 products; the installer alone is a product
- **Problem.** Alpha includes: dual-era MCP server, full OAuth AS (CIMD+DCR+static+TOTP), gateway with container runners, vault with document OCR, Telegram user client + bot, IMAP/SMTP, notes with git + web viewer, analytics + telemetry, `deploy` hosting, auto-updates with rollback, restic backups, federation between servers, and a cross-platform migrating installer for two OSes and three clients. The final test (one line → everything migrated) depends on all of them.
- **Failure.** M7 (federation) is reached months late; the installer — the actual alpha test — is built last (M5) against moving targets, and is the least tested part.
- **Severity.** blocker (schedule).
- **Fix — cut or stub for alpha (move to alpha-2):**
  | Item | Alpha treatment |
  |---|---|
  | Federation / "Soul net" (§13) | Cut. Reserve `/.well-known/selfmcp-federation` and the `origin=federation:*` enum only. |
  | `deploy` hosting (§9.3) | Cut (needs image builds on 2 GB + subdomain certs). |
  | Embeddings (§3.8) | Cut; FTS + trigram + tags (item 15). |
  | Document OCR | Optional extra; keyword + review only by default (item 8). |
  | Auto-update | Notify-only + one-click/CLI update with rollback (item 26). |
  | Telegram in installer | Post-install panel step (item 24). |
  | Deleting Obsidian vaults | Not offered (item 18); only duplicated MCP configs. |
  | Windows | **Kept**, narrowed to Windows 11 x64; Claude Code (Git Bash) + Codex (PowerShell). |
  | Claude Desktop / Cursor config rewrite | Report + instructions only; no automatic rewrite. |
  Reorder milestones: fake VPS + provisioner + minimal server (`/healthz`, static-token MCP with `status`) first, so the one-line install is exercised end to end from week one and every later module lands into an installable product.

---

## Mandatory 5

1. **Agent-safe installer packaging and control flow.** Publish the installer as a wheel (PyPI or release asset — no `git` needed); `start` detaches and returns in seconds, `status --wait ≤480s` / `resume` drive it; all human input in the browser wizard; per-shell README blocks (macOS, Windows Git Bash for Claude Code, Windows PowerShell for Codex with explicit network/file escalation); Windows 11 x64 as the supported Windows target. (items 1–5)
2. **Provisioning that survives a real fresh VPS.** Wait for cloud-init/dpkg locks, fully non-interactive apt with `NEEDRESTART_MODE=a`, reboot step; sshd drop-in `00-selfmcp.conf` verified via `sshd -T` and a rejected password attempt; external 80/443 probe from the laptop and LE staging dry run before production ACME; hostname fallback chain own domain → sslip.io → LE IP certificate; server-side install state + recovery kit. (items 9–14)
3. **A measured 2 GB budget instead of an assumed one.** M0 measurement on a real 2 GB VPS including host daemons; cut embeddings from alpha; split runner install (one-shot, 512 MB, cached volume) from runner run; max 2 runners; maintenance mode (worker + runners stopped) during updates. (items 15–17)
4. **Hard data-safety gates in migration.** No Trash until per-file hash verification, a verified off-box backup, and a working `self` call from each rewritten client; no Trash for Obsidian vaults in alpha; never modify project `.mcp.json`; client rewrite order add → login → verify → remove with `rollback-clients`; reversible redaction map and report-only entropy hits; real Recycle Bin quota checks on Windows. (items 18–23, 27)
5. **Cut scope and build the test rig first.** Federation, `deploy`, embeddings and auto-apply updates out of alpha; Telegram as a skippable post-install step; fake VPS (kind-style: private cgroupns, `/var/lib/docker` volume, 2 GB memory cap) and a nightly throwaway-cloud-VM job for Windows-native + real LE as milestone-0 deliverables, with backup→destroy→restore in the e2e suite. (items 24, 26, 28–30)
