# tests/e2e/

Purpose: end-to-end checks against real containers (marker `e2e`). Skipped unless the
make target sets its switch, so `uv run pytest` stays Docker-free.

| Test | Started by | Proves |
|---|---|---|
| `test_fakevps.py` | `make fakevps-e2e` | provisioning from scratch (no `unavailable` steps, owner bootstrap token 0600); live sshd offers publickey only; HTTPS `/healthz` with a pebble certificate; `/mcp` 401 + `resource_metadata`; static token: `server/discover`, `tools/list` (modern + legacy), `notes_write` with the commit in git, fixture `echo` via `search_tools` + `call_tool`; access and error logs without query strings; second run changes nothing, < 2 min |
| `test_fakevps_connectors.py` | `make fakevps-e2e` | orchestrator service + host firewall chains; on-demand fixture via MCP; event-burst x2 -> only the bound rule notifies; mail x2 vs GreenMail through the egress proxy + `mail.received` rule; multi-step login on the setup page (owner password + TOTP, answers not logged); packet probes from a runner network; bridge socket subpath + token; `docker stats` (ADR 0032) |
| `install/test_install_provision.py` | `make e2e-install-provision` | installer phases 1/3/4 on a fresh bed (own project `selfmcp-e2einstall`, ADR 0064): password typed in the wizard once, then password SSH refused for root and the admin user; ufw, fail2ban, security-only unattended upgrades, Docker >= 26, laptop probe with banner; sslip.io name via staging then production pebble; vaultd healthy on its own DB role, worker uid 10002; server copy = installer state; re-run changes nothing; IP certificate fallback and own-domain branch |
| `install/test_install_local.py` | `make e2e-install-local` | `start --local` on this machine's Docker (project `selfmcp-e2elocal-<run id>`): real Docker preflight, compose `local` profile + vaultd overlays, `/healthz`, vaultd's own DB role, then phases 5-13 on the macOS synthetic home against the stack's real `/setup/api`; one static token per rewritten client bound to the device, real MCP `status` calls with it; DONE (ADR 0067, 0073) |
| `export/test_export_import.py` | `make e2e-export-import` | M6 (ADR 0075): Local A (setup API owner + vault, device, MCP note) → `selfmcp export` → fresh fake VPS (own project `selfmcp-e2eexport`) → `selfmcp import` with the password → `restore-keys` → device, owner, vault ciphertext and notes history there, no sign-ins moved, a new token works → export → fresh Local B → import with the phrase; A's token 401 on B |
| `guest/test_guest_share.py` | `make e2e-guest` | M7 (ADR 0093): Local stack of its own (`selfmcp-e2eguest-<run>`, vaultd) + remote fixture; owner setup API, notes and a vault item bound to the fixture; Share over the real panel (space, notes folder, link with notes write, thread, a tool + use-only secret approved with a code); a second Claude Code-like profile adds the mini-prompt; guest stays in the space (commit `guest:`), thread, tool call drafted and run with the secret injected (result scrubbed), send draft the guest cannot approve, IMP attempts refused; owner AI sees `guest:` provenance; revoke -> 404 < 1 s, pending draft rejected; link token in no log, file or DB dump |
| `test_local_smoke.py` | `make local-smoke` | Local mode: `/healthz`, `/readyz` (real Postgres), `/mcp` 401, loopback-only bind, no Caddy; bootstrap token: discover, tools/list (both eras), `notes_write` commit |

`probe.py` runs inside the app image on the fake VPS network (real DNS name, port 443,
pebble's live root). It prints JSON and never prints the token. `PROBE_STEPS` runs
`search_tools`/`call_tool` steps; `PROBE_SETUP` drives a connector setup page.

Test: `make fakevps-e2e`; `make e2e-export-import`; `make e2e-install FIXTURE=macos|windows`; `make e2e-install-local`; `make e2e-guest`; `make local-up && make local-smoke`.
