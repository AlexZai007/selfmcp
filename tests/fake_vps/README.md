# tests/fake_vps/

Purpose: a disposable "fresh Ubuntu 24.04 VPS" (ARCHITECTURE §17.1) for provisioning
tests: systemd + sshd with root password login, no Docker; run privileged, capped at 2 GB.
Plus `pebble` as the ACME CA (site name `selfmcp.test`).

| File | What |
|---|---|
| `Dockerfile`, `entrypoint.sh`, `sshd-cloud.conf` | the fake VPS image |
| `pebble-config.json` | pebble validating on ports 80/443 |
| `compose.yaml` | fakevps + pebble on one network (ports on 127.0.0.1: 2222, 8088, 8443, 15000) |
| `harness.py` | up/down, provisioning config, image archive, probe runner, docker stats |
| `overlay/` | test-only compose overlay: the WS4 remote fixture as upstream `fixture` |

Interface:
- `make fakevps-up` / `make fakevps-down` (down removes the bed, its volumes and SSH state).
- `make fakevps-e2e`: fresh bed -> provision -> HTTPS smoke -> second run idempotent.
  `FAKEVPS_REUSE=1` keeps the current bed. Ports: `FAKEVPS_SSH_PORT`, `FAKEVPS_HTTP_PORT`,
  `FAKEVPS_HTTPS_PORT`.
- State and artifacts (`docker-stats.txt`) live in `.state/` (git-ignored). The root
  password is random per bed.

Needs: Docker with privileged containers (Docker Desktop: give the VM >= 6 GB).
