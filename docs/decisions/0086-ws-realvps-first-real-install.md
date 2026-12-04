# 0086 — WS-RealVPS: the real installer on a real VPS (Ubuntu 26.04, real Let's Encrypt)

Date: 2026-12-04. Status: accepted (done on a real host). PLAN B2 (partly unblocked), WS-V
items 7, 8, 9. Touches ARCH §1.2, §13.4, F13. Reads ADR 0064, 0070, 0071, 0073.

## Context
Every install so far ran on the privileged fake VPS with pebble (ADR 0064). The owner gave a
disposable test VPS: 1 vCPU (x86_64), 2 GB RAM, 38 GB disk, fresh **Ubuntu 26.04.1 LTS**,
root reachable only with the owner's SSH key (no root password, the common case at
providers that take a key at order time). The repository holds no address or key: the
harness reads `SELFMCP_REAL_VPS_HOST` / `SELFMCP_REAL_VPS_KEY`.

## Method
From a macOS laptop (arm64): `linux/amd64` app and vaultd images built with buildx, uploaded
as gzip archives; the daemon's phases 1/3/4 (`provision.phase_set`) with a scripted wizard
(fingerprint "provider does not show it"); then the owner through the real setup API
(`HttpOwnerSetup`: password, TOTP enrolment + confirm, statistics off), a static token from
`selfmcp token create`, and checks over public HTTPS with **public roots only** (certifi).
`make realvps-e2e` / `tests/e2e/realvps/` (README there).

## Found on the real host and fixed
1. **Key-only providers could not be installed.** Phase 3 always asked for the root
   password; `--ssh-key` ("instead of a password") was only used for the admin user. Now,
   with `--ssh-key` and no password, the key logs in once as the initial user (after the
   host key is shown and recorded), creates the admin user with the same key and proves a
   key login; if the key is refused the form asks for the password as before
   (`detail.initial_login` = `key` | `password`). The owner's key keeps working for root
   (`PermitRootLogin prohibit-password`) and is the admin user's key.
2. **Ubuntu 26.04 supported** next to 24.04 (`SUPPORTED_UBUNTU`). Docker's apt repository
   serves 26.04 (Engine 29.10.1, Compose v5.8.1); sudo-rs, OpenSSH 10.2, ufw 0.36.2 and
   fail2ban 1.1.0 work with the existing steps unchanged, except:
3. **OpenSSH 10 prints `permitrootlogin prohibit-password`** in `sshd -T` (9.x printed
   `without-password`). The hardening check refused a correct host; both spellings are
   accepted now, anything else still fails.
4. **Laptop DNS is not the internet's.** The laptop sat behind a "fake-ip" VPN that answers
   every name from 198.18.0.0/15, so `<ip-dashed>.sslip.io` "did not resolve to the server"
   and the chain fell through to the IP certificate. The chain now also asks the server's
   own resolver (`getent ahosts`, names validated first) and uses the union, with a plain
   note when the two differ. Staging-first still proves the name before production.
   Fake VPS runs keep their override resolver.

## Results (2026-12-04)
| Check | Result |
|---|---|
| Fresh install (phases 1/3/4) | run 1 stopped at item 3 after Docker was installed; run 2: done in 255 s incl. 220 MB image upload, ended on the IP certificate (item 4) |
| LE IP certificate (WS-V #7, Caddy 2.10.2) | staging, then production issued; `shortlived` profile: 160 h validity (Dec 4 → Dec 11), SAN `IP Address`, issuer YE1. Client acceptance by Claude Code/Codex/claude.ai still needs the owner's accounts |
| sslip.io (WS-V #9) | hostname change (`hostname_change`, the panel's future flow): staging, then production for `<ip-dashed>.sslip.io` in 112 s, 90-day certificate from YE1; no rate limit hit. sslip.io still not on the PSL (F13 stands) |
| Re-run | 75 s, keeps sslip, no new certificate; `hostname.json` records both names |
| Hardening | password SSH refused for the admin user and a random user (live sshd), root password locked, ufw active (deny incoming; 22, 80, 443), fail2ban sshd jail, unattended-upgrades security-only, 2 GB swapfile |
| Owner key | logs in as root and as `selfmcp` after hardening |
| Owner | created via setup API, TOTP confirmed, 10 recovery codes; credentials only in git-ignored `build/realvps/owner.txt` (0600) |
| MCP, static token | `/healthz` 200; unauthenticated 401 with `resource_metadata`; `initialize` (2025-06-18) → `tools/list` (7 service tools) → `overview` and `search_tools` without errors; SDK client in auto mode negotiates 2026-07-28 with `server/discover` |
| OAuth from a script | 401 → PRM → AS metadata → DCR 201 → authorize (password + TOTP, Origin + Sec-Fetch-Site checked, device picker) → code + PKCE S256 → token (1 h, refresh) → MCP calls → refresh rotates → a replayed code is refused and revokes the family (token → 401) |
| Memory, 1 vCPU / 1.9 GiB usable (WS-V #8, partial) | idle after boot: host used 795 MiB, available 1114 MiB, swap 0. Under 300 MCP calls (10 parallel, 21 req/s from the laptop): host used ≤ 895 MiB, available ≥ 1013 MiB, swap 0; app ≤ 158 MiB, worker 131, postgres 70, vaultd 45, caddy 17. No connectors, no embedder, no runners |
| Restart / reboot | `docker compose restart`: healthy in 5 s; host reboot: healthy and MCP 200 in 51 s, ufw and swap back |

## Decisions
- Ubuntu 26.04 is a supported target next to 24.04; the fake VPS stays on 24.04 (cheap
  regression bed), the real VPS covers 26.04.
- `--ssh-key` is the documented path for key-only providers (no password ever asked).
- The server's resolver is a second opinion for the hostname chain on real hosts.
- `make realvps-e2e` is the manual/nightly real-host acceptance; it needs only the two env
  vars and is idempotent (no new certificate on a re-run).

## Not done, and why
- Embedder (int8) and two idle runner containers on this host (WS-V #8 remainder): no
  published runner/embedder images for amd64 yet (B8); measure when they exist.
- Update and backup on the real host: the updater needs a signed release feed and the
  backup a restic target and image (B8) — not cheap here.
- Real AI clients (Claude Code, Codex, claude.ai) against this server, instruction canary,
  OAuth fixtures of real clients (WS-V #2–6, B2/B4): need the owner's accounts. The server
  is left running for that.
- The images on the server were built from the working tree of 2026-12-04 (uncommitted
  work of parallel workstreams included); a re-run with fresh images re-uploads them.
- ARCH F13: sslip.io and LE IP certificates work today; client acceptance of IP-SAN
  certificates remains *(verify)*.
