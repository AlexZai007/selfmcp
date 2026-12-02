# 0011 — WS7: fake VPS, deploy stack, minimal provisioner, Local mode

Date: 2026-12-03. Status: implemented by WS7 (M1). Touches PLAN M1 WS7, ARCHITECTURE §1.2,
§1.3, §4.3, §13.4, §17.1.

## Context
PLAN M1 WS7 asks for a privileged fake VPS with pebble, a compose stack behind Caddy, a
minimal SSH provisioner and Local mode. Building it surfaced details the design did not fix.

## Decisions
1. **No pebble-challtestsrv.** Pebble resolves the site name through Docker's DNS, where the
   fake VPS carries the network alias `selfmcp.test`. Containers *inside* the fake VPS cannot
   use that DNS, so the provisioner writes `compose.override.yaml` with `extra_hosts`
   (`pebble:<ip>`, discovered at run time). Config field: `extra_hosts`.
2. **Fake VPS volumes**: `/var/lib/docker` **and** `/var/lib/containerd` are named volumes.
   Docker 29 stores images in containerd's snapshotter; overlay-on-overlay fails otherwise.
3. **Migrations run in the app's start script** (`deploy/app-start.sh`: `selfmcp db upgrade`
   then `serve`), not in a one-shot service: one-shot containers restart on every
   `compose up`, which would break the idempotency check. Safe because migrations are
   expand-only (ARCH §1.1). The worker starts after the app is healthy.
4. **App runs 1 uvicorn worker by default** (`SELFMCP_APP_WORKERS`), not 2 (ARCH §1.2):
   MCP sessions live in process memory; two workers need sticky routing first (WS1).
5. **Caddy `mem_limit` 64m**, not 40m (ACME + TLS headroom); measured ~13 MB idle.
6. **Images by pinned tag in M1** (`pgvector/pgvector:0.8.1-pg16`, `caddy:2.10.2-alpine`),
   not by digest from a GHCR mirror (M6 release work). The locally built app image reaches
   the fake VPS as a `docker save` archive (upload + `docker load`, skipped when the archive
   hash is unchanged).
7. **Modes are compose profiles**: `cloud` adds Caddy; `local` adds a one-shot static-token
   bootstrap. Core services have no profile. The app always publishes `127.0.0.1:8000`
   (Local endpoint; health probe in Cloud). `COMPOSE_PROFILES` is written to `.env`.
8. **DOCKER-USER rules** ship as `deploy/host/selfmcp-docker-user.sh` plus a systemd unit
   (re-applied when Docker restarts) instead of an `iptables-restore` file. The runner and
   deploy address pool `10.213.0.0/16` is reserved for the M3 orchestrator.
9. **Admin user** `selfmcp` gets passwordless sudo (provisioning is non-interactive); root's
   password is locked after the hardening checks pass.
10. **`unavailable` is not `skipped`.** Only `swapfile`, `ntp`, `reboot`, `provider_probe`
    may be skipped, only with `env=fakevps`, and only when the target really is a container.
    A step whose feature is missing from the app build (e.g. owner bootstrap) reports
    `unavailable`.
11. **E2E HTTPS client runs in a container** on the fake VPS network (`tests/e2e/probe.py`
    in the app image), so the site name, port 443 and pebble's live root are used exactly as
    on the internet; no host DNS overrides.
12. **Entry point** until M5: `python -m selfmcp_installer.provision run|local-env`.

## Consequences
- ARCHITECTURE §17.1's `docker run` recipe gains the containerd volume and loses
  challtestsrv; §1.2 caddy limit and app worker count differ as above.
- WS1 owns making 2 workers safe; WS0 owns proxy-header trust and query-free access logs in
  uvicorn (Caddy's log is already query-free).
