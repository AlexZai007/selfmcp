# 0087 — Integration of WS-RealVPS and WS-LocalMCP, review fixes

Date: 2026-12-04. Status: accepted (done locally). Integrates WS-RealVPS
([ADR 0086](0086-ws-realvps-first-real-install.md)) and WS-LocalMCP
([ADR 0085](0085-ws-localmcp-keep-or-move.md), review fixes in its #8). Touches
REQUIREMENTS (installer steps 2 and 6), ARCH §13.3 (ssh phase), PLAN B2.

## Context
Both workstreams were reviewed adversarially. WS-LocalMCP's two major findings (the panel
Connect paste lost the owner's last word; `--flag=/path` and loopback URL arguments were
not seen as local) and its minor ones were fixed by the builder and recorded in ADR 0085
#8. WS-RealVPS had no blocker; its review left test-coverage and document gaps.

## Decisions
1. **Shared documents.** REQUIREMENTS installer step 2 names Ubuntu 24.04 or 26.04; step 6
   says the installer suggests keep-or-move per MCP and the owner decides. PLAN B2 no
   longer asks the owner for a VPS (one was given); only real-client sessions remain.
2. **Real VPS checks state what they claim.** `test_host_hardening` now also asserts:
   vaultd logged `exclusive: True`; `hostname.json` records the Let's Encrypt production
   directory for the current name (the old check was always true for sslip); TCP
   listeners on any address are only 22/80/443 (`ss -Htln`); no container publishes a
   port on a non-loopback address except caddy's 80/443 (`docker ps`). ufw alone does not
   prove this, because Docker-published ports bypass it. These new checks were verified
   against saved facts only; the next `make realvps-e2e` run checks them live.
3. **`--ssh-key` edge cases.** A key the installer cannot read (passphrase; no ssh-agent
   support) stops the ssh phase with `needs_user` and a plain message instead of a crash.
   A `--ssh-key` path that does not exist still gets a fresh installer key, but that key
   is not offered to root first: the password is asked at once.

## Why
- The review could not prove "only 22/80/443 are reachable" from the laptop (its fake-ip
  VPN accepts every port), so the proof moves to the server's own view.
- A passphrase key is common for personal keys; a traceback is not an answer for a
  non-technical owner.

## Results (integrated tree)
| Check | Result |
|---|---|
| `make ci-local` | all run steps green; unit-native 4256 passed / 20 skipped, unit-linux 4246 / 30, integration 120 / 2; Windows not run (B1/B7) |
| `make fakevps-e2e` | 15 passed |
| `make e2e-install FIXTURE=macos` | flow 144 passed / 2 skipped; provision 12 passed / 1 skipped |
| gitleaks v8.30.1 `git` over full history | no leaks, 47 commits (after commit d587fb0) |
| test VPS address in tree or history | absent |

## Not done
- `make realvps-e2e` was not re-run here (the VPS is named only by the builder's
  environment). ssh-agent support for the initial login is not built.
