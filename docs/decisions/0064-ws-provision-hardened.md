# 0064 — WS-Provision: installer phases 1/3/4, hostname/TLS chain, vaultd by default

Date: 2026-12-04. Status: accepted (done locally). PLAN M5 "Boundaries" `installer/{ssh,
provision}/**`. Touches ARCH §13.3, §13.4, §17.1. Reads ADR 0004, 0020 (#11, #28), 0049
("Not done"), 0059, 0061.

## Context
M1 shipped a provisioner with a fixed site name and no vaultd (ADR 0049 #7 kept vaultd an
overlay because the installer did not ship its image, role or worker uid). M5 needs all of
ARCH §13.4 behind the daemon's phase protocol (ADR 0061), testable on any OS, and a
`make e2e-install` run on the fake VPS.

## Decisions
1. **Phases for the daemon** (`provision/phase_set.py`, the `PHASE_PROVIDERS` entry
   `provision`): `preflight` (this computer: OS version, uv path, free disk, `~/.selfmcp`
   writable, TCP to the SSH port; a sandbox is a plain `NEEDS_USER`), `ssh`, `provision`.
   Installer settings beyond the state come from `FlowContext` (`ssh_key_path`,
   `bundle_dir`, `app_image`) and `extra["provision"]` (merged into `ProvisionConfig`).
   For cloud installs `phases()` also sets the daemon's `server_state` (SSH store of
   `/opt/selfmcp/install-state.json`) and `setup_token` (`selfmcp admin setup-token` in the
   app container over the key); local mode keeps its own.
2. **The password is used in phase 3 only.** The host key is fetched before any
   authentication (`ssh.fetch_host_key`), shown in the wizard with "matches / provider does
   not show it / different (stop)", recorded, and only then is the password sent, so it
   goes only to the key the owner saw. One password login creates the admin user with the
   installer key; a fresh key login must work. Three refused passwords → `NEEDS_USER`. A
   changed host key → `NEEDS_USER` with the `--reset-host-key` explanation. The optional
   own domain is asked on the same form and kept in the phase detail. Phase 4 runs on the
   key alone.
3. **Hostname/TLS chain** (`provision/tls.py`, steps `hostname_tls`): own domain only when
   its A/AAAA already points at the server (laptop DNS) → `<ip-dashed>.sslip.io` → a
   certificate for the IP (`https://<ip>`, LE `shortlived` profile; the issuer sits in the
   Caddy site block, see "Found by the e2e"). Every candidate is issued by staging first; production only after staging
   stored a certificate. A rate limit or a DNS/identifier/CAA refusal moves to the next
   candidate (a rate-limited name is paused 7 days); anything else stops with the CA's
   reason after `tls_timeout`. Success = Caddy stored the certificate under that CA's
   storage key **and** the server serves a certificate the production trust accepts
   (`curl --connect-to`). `<deploy_dir>/hostname.json` records issued names, so a re-run
   verifies instead of issuing. A changed URL rewrites `.env` and recreates app/worker.
   The own domain pointing elsewhere is a note, not a stop: the panel's "change hostname"
   flow takes over later. `hostname_chain: false` keeps the M1 fixed-site behaviour (the
   M1 `make fakevps-e2e` bed uses it).
4. **vaultd is on by default** (closes ADR 0049 "Not done" for the installer only
   **partly**: vaultd has its own role, but the app still reads the vault tables as the
   database superuser, see "Not done"):
   `compose.vaultd.yaml` + `compose.peers.yaml` are deployed and listed in `COMPOSE_FILE`
   (worker as `10002:10001`), the `vaultd` image is part of `images`, and step
   `vault_db_role` runs `selfmcp-vaultd db-role` after the app migrated the vault tables
   (admin URL only through the environment), writes `SELFMCP_VAULTD_DATABASE_URL` for role
   `selfmcp_vault` (password generated once, kept), and recreates vaultd. Until then vaultd
   uses the shared role, the start path `make vault-stack-e2e` proves. Step `stack` then
   requires every service running and healthy.
5. **Host policy added**: `unattended-upgrades` security-only (`#clear` of the origin lists,
   then security origins) with automatic reboot off, verified with `apt-config dump`;
   fail2ban sshd jail on every `sshd -T` port (on a fake VPS the test host is ignored,
   logged); Docker Engine ≥ 26 enforced (ARCH R33).
6. **Laptop port probe that a proxy cannot fake**: the throwaway responder sends a random
   banner the laptop must read back; when Caddy already listens, 80 must answer HTTP and 443
   a TLS handshake (an alert counts, an accept-and-close does not). `NEEDS_USER` names the
   closed ports and links the firewall docs of six providers. On a fake VPS the probe runs
   when `probe_port_map` gives the published ports (no longer a skip in e2e-install).
7. **Server state copy**: under the installer, `install-state.json` is exactly
   `InstallState.server_copy()`; provisioning facts go to `provision.json`.
8. **Windows on any host**: `ssh.write_private(windows=, run=)` makes the order empty file →
   `icacls` owner-only → key bytes testable on macOS/Linux; `uvx_path` and the OS check use
   `PureWindowsPath`/`Host(kind="windows")`.
9. **`make e2e-install-provision`** (`mk/provision.mk`, `tests/e2e/install/`): own compose
   project `selfmcp-e2einstall` (bed + two pebbles sharing one network namespace as
   `pebble:14000` production and `pebble:14001` staging + `pebble-challtestsrv` answering
   every name with the bed's IP). Docker volumes are never removed: `up` recreates the bed
   container and empties its inner Docker directories in place.
10. Disabled features (`vault: false`, `fail2ban: false`) report `ok` with "off", never
    `skipped`: `skipped` stays reserved for `FAKEVPS_SKIPS`.

## Not done, and why
- The app's database role is still the Postgres superuser, so vaultd logs
  `exclusive: False` (a superuser reads every table). A non-superuser app role needs
  `deploy/compose.yaml` (shared) to stop using `POSTGRES_USER` for the app.
  The e2e keeps this visible as a strict expected failure
  (`test_vault_tables_readable_by_vaultd_only`).
- **Cloud mode works only from a source checkout with uploaded image archives** (M5
  release blockers, recorded in PLAN M5 Status): production image refs
  (`selfmcp-vaultd:dev`, app) are local tags, GHCR digests are M6; the wheel does not ship
  `deploy/` and `packages/vaultd/compose.*.yaml` (`repo_bundle` finds them in a checkout
  only); the server CLI has no `selfmcp admin setup-token` (only `bootstrap`/`token`), so
  the owner phase in cloud mode fails until WS-Flow/server adds it. Phase 4 now refuses
  plainly before any work (`release_check`: "this installer build cannot set up a cloud
  server yet: it lacks …") instead of a validation error or a failed `docker pull`.
- Encrypted swap; client acceptance of IP-SAN certificates (ARCH *(verify)*); real LE
  staging/production and sslip.io (B2, weekly nightly); provider docs links unverified.
- The rate-limit fallback is covered by unit tests only (pebble does not rate-limit).

## Found by the e2e and fixed here
- `caddy reload` keeps the certificate cache: after staging, production was never asked.
  Issuer changes now restart Caddy.
- A new Caddyfile written before `compose up` was never loaded (bind-mounted file, Caddy
  not recreated). `compose_up` restarts Caddy when the Caddyfile changed (also an M1 bug
  on re-runs with a changed site).
- Caddy gives an IP its internal CA despite a global `cert_issuer`; the issuer is now in
  the site block. Clients send no SNI to an IP, so IP mode sets `default_sni <ip>` (also
  needed behind provider NAT).

## Independent review fixes
11. **A re-run keeps a working hostname.** `hostname_prepare` selects the name recorded in
    `hostname.json` when it holds a production certificate and is still a candidate, and
    only verifies it; earlier candidates (own domain, sslip after a refusal or after a
    rate-limit pause ended) are a note pointing to the panel's "change hostname", never an
    automatic move that would change `canonical_url` under rewritten clients. When the
    recorded name is no longer a candidate (DNS moved, IP changed) the chain moves on, and
    any error during that move puts the previous Caddyfile and `.env` back (snapshot taken
    before `deploy_files`) and restarts Caddy / recreates the app. The owner's move is the config
    flag `hostname_change` (what the panel's "change hostname" will set); the e2e
    own-domain case now first proves a plain re-run keeps the IP, then moves with it.
12. Phase 4 records `password_auth_disabled: true` when `sshd_hardening` passed (the
    recovery kit reads it); phase 3 drops the stdin password from daemon memory after the
    key login works.
13. The port-probe responder falls back to an IPv4 socket on hosts booted without IPv6,
    and the probe fails with a plain error when the responder unit is not active instead
    of reporting open ports as closed.
14. ARCH §13.3, §13.4, §17.1 updated; `tests/e2e/install/README.md` added. The M1 bed can
    run beside another one (`FAKEVPS_PROJECT`, `FAKEVPS_STATE`, `FAKEVPS_*_PORT`).
Rejected: wiring `make e2e-install FIXTURE=…` here — it spans both home fixtures and the
whole flow (integrator, PLAN M5 acceptance); `deploy/compose.yaml` app role — shared file,
not in `installer/{ssh,provision}/**`.

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/installer/tests/provision packages/installer/tests/ssh -q` | 137 passed |
| `uv run pytest packages/installer -q` | 637 passed, 4 skipped (other workstreams included) |
| `make e2e-install-provision` (fresh bed) | 9 passed in 185 s (first provision incl. Docker install and two CAs; re-run 2 s, no change; IP and own-domain switches 23 s each) |
| `make ci-local` | all run steps passed (unit-native 3702 passed; integration ok); Windows not run (B1/B7) |
| `make fakevps-e2e` (M1 bed) | first try not run (bed `selfmcp-fakevps` in use; its `down -v` removes volumes) |
| after review: `uv run pytest packages/installer -q` | 693 passed, 4 skipped |
| after review: `make fakevps-e2e` on a second bed (`FAKEVPS_REUSE=1 FAKEVPS_PROJECT=selfmcp-fakevps-wsprov`, own state dir and ports, `APP_IMAGE=selfmcp-app:wsprov`) | 15 passed in 328 s: no regression from the new default steps (fail2ban, unattended upgrades, Docker ≥ 26, `stack` wait, Caddy restart) |
| after review: `make e2e-install-provision` | 9 passed, 1 xfailed (vault exclusivity, strict) in 180 s |
| after review: `make ci-local` | all run steps passed; Windows not run (B1/B7) |
