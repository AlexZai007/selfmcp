# 0029 — WS-C2: orchestrator, bridge, runners

Date: 2026-12-03. Status: accepted (partial: fake-VPS packet probes pending). Implements PLAN M2a WS-C2: ARCH §4.4
(install), §4.7 (run modes, limits, volumes), §4.8 (isolation), §4.9 (bridge side of events);
ADR 0020 #7, #8, #9, #10, #11, #34, #35. Touches ARCH §4.7, §4.8.

## Context
Connectors run in containers the app must never control directly: only the orchestrator
holds docker.sock. The bridge inside each runner is untrusted, the runner network must not
reach core, and an `allow` runner may reach only approved CIDRs and names. The dev machine
runs Docker Desktop with Engine 24 (API 1.43, no volume `subpath`) behind a VPN that answers
every DNS query with a fake IP.

## Decisions
1. **Orchestrator** = Starlette app over an `httpx` Docker client on the Unix socket (API
   negotiated down from 1.45). Container bodies are built only from validated pydantic models
   and fixed settings: `cap_drop ALL` (+ `SETUID/SETGID` for the bridge to drop to its uids),
   read-only root, `no-new-privileges`, `Init`, pids/memory(=swap)/CPU limits, tmpfs `/tmp` and
   `HOME=/tmp/home` (a tmpfs owned by uid 10001, `run.tmpfs_mb` <= 256), no binds, devices,
   host namespaces or privileged mode reachable through the API. Unknown keys are rejected.
2. **Install ≠ run.** One install at a time, queue 3; the install container (512 MB, uid
   10001, writable root) builds into a fresh per-install artifact volume that runners mount
   read-only at `/app`. Its network is an `allow` network whose only way out is the egress
   proxy with the registry/git hosts of the install (checked against
   `SELFMCP_ORCH_INSTALL_HOSTS`). npm uses `--ignore-scripts`, pip `--only-binary :all:`
   unless `allow_scripts` (the owner's approval) is set; git is pinned by full SHA, local by
   tarball sha256. OCI is pulled by digest from allow-listed registries only.
3. **OCI in M2a** runs only images built on a SelfMCP runner base (label
   `io.selfmcp.runner-base`, they carry the bridge). Arbitrary third-party images need an
   attach bridge and move to M4 with third-party registries (ADR 0020 #38).
4. **Networks.** One bridge network per runner. `none`: internal. `public`: own /28 from
   10.213/16. `allow`: own /28 from 10.214/16 shared only with the egress proxy, so
   `enable_icc=true` there (the proxy is the only other member; ARCH said `false`).
   **Fail closed:** unless `SELFMCP_ORCH_FIREWALL=host`, `allow` and install networks are
   `Internal` (the proxy reaches the internet over its own `selfmcp-egress` network), and a
   RunSpec with `network.cidrs` is refused ("CIDR egress needs firewall=host"). Local mode /
   Docker Desktop therefore has proxied names only; raw-TCP CIDR egress (MTProto) needs the
   host rules. Without this a non-internal network reached 1.1.1.1 by IP on Docker Desktop.
   DNS points to `127.0.0.1` inside the runner, not an unroutable address: Docker's
   resolver then forwards into the runner's own namespace where nothing listens. With
   `192.0.2.1` the dev Mac's VPN still answered (fake IPs), so "no DNS" did not hold.
5. **Firewall** is applied by the host, never by the orchestrator: it writes
   `<state>/<name>.rules` (`subnet`, `serial`, `accept <cidr>`) for every allow runner **and
   every install network**, and `deploy/docker-user.rules apply` rebuilds chain
   `SELFMCP-ALLOW` in DOCKER-USER (established on, port 53 off, own subnet on, listed CIDRs
   on, rest of 10.214/16 dropped) and chain `SELFMCP-INPUT` in INPUT (both runner pools ->
   host dropped: gateway IPs, public IP, sshd; FORWARD rules never see those packets). Only
   then it writes the serial to `<name>.applied`; the orchestrator starts the container
   after that ack (`FIREWALL_ACK_TIMEOUT_S`, 15 s, else the start fails). A name without a
   file reaches nothing. Runner networks have no IPv6 in alpha, so IPv6 `accept` entries are
   ignored with a warning.
11. **Proxy ports.** A host-name entry without a port allows any TCP port on that name
    through CONNECT (the owner approves hosts, not ports); `name:port` pins one port.
    Manifests cannot carry ports (WS-C1 accepts `{config.x}` or a bare name), and the mail
    connector reaches `{config.imap_host}` on 993 and `{config.smtp_host}` on 465/587. The
    old 80/443 default for portless entries was not in ARCH and denied mail.
12. **Ids.** `RunSpec.connector`/`InstallSpec.connector` use core's connector id rule
    (`^[a-z][a-z0-9-]{0,39}$`, copied; a test keeps it equal); `instance` keeps
    `^[a-z][a-z0-9_]{0,31}$` (WS-C3's `u_<ns>`). Every repo manifest maps to a RunSpec.
6. **Bridge socket.** Engine >= 26: one volume, per-instance `subpath`. Older engines only
   with `SELFMCP_ORCH_ALLOW_LEGACY_ENGINE=1` (dev): a per-instance `local` volume bind-backed
   to the same directory. Mounts use `NoCopy`, otherwise Docker copies the image's directory
   owner over the helper's `chown`.
7. **Bridge on threads, not asyncio.** Importing asyncio pulls in ssl and puts the bridge at
   23 MB RSS; the threaded standard-library bridge (no dataclasses, hmac, urllib) measures
   11 MB at start and 12.2 MB after 400 events and a burst (`healthz.rss_kb`), under the
   15 MB budget, so no static binary is needed (#34). A probe runner container (bridge +
   a Python stdio server) used 43–45 MB.
8. **Locks and supervision.** Per-instance lock; `start` is refused while it is held or a
   container runs; `restart` = Docker stop (SIGTERM, kill after 30 s) -> wait -> remove ->
   start. A 5 s tick handles crashes (service: backoff 1/5/30/120 s, then `error`; reset after
   10 min stable; on-demand: stopped until the next call), idle stop and the 10-min volume
   quota sample. The quota sample runs as its own task (60 s per volume, usage stops at
   1M files), never inline in the tick; every tick decision is re-checked under the lock
   (same container id, still idle), so a `restart`/`ensure` landing in between wins. After
   an orchestrator restart runners are adopted from labels; their secrets are not
   recoverable, so a crashed adopted service becomes `needs_start`.
9. **Secrets (M2a stub).** `RunSpec.secret_env` carries resolved values over the core
   network (excluded from `repr`, labels and logs; registered with the log scrubber). On
   adoption the scrubber is rebuilt from the container env (label `selfmcp.secret_env_keys`
   holds the names only) plus both bridge tokens; logs answer 409 until the app calls
   `/scrub` again (its TTL setup answers live only in the app). M3
   replaces it with env refs resolved by vaultd for the orchestrator peer. File injection
   (`/run/secrets`) is not built in M2a.
10. **Remove** copies each volume into `<data volume>/trash/<ts>/<volume>` with a helper
    container, compares sha256 manifests, and removes the volume only when they match;
    without a configured trash volume it refuses. FIFOs, sockets and device nodes are never
    opened or copied; both manifests record them as `special:<type>`.
13. **Smaller hardening.** Bridge event queue capped at 2 MB (secret updates 1 MB), oldest
    dropped and counted; git install URLs must be `http(s)://`/`ssh://` with a host, cloned
    with `--` and `protocol.allow=never` except http/https/ssh; API path parameters are
    validated (422) and bodies are read with a hard 48 MB limit, not by Content-Length;
    runner and proxy base images are pinned by digest.

## Why
Building bodies from a closed model keeps the Docker socket's power out of the app's reach.
Facts measured on the dev host (fake-IP DNS, Engine 24, asyncio RSS) changed three design
details; each change keeps the property ARCH asked for and has a test.

## Results (local, Docker Desktop, Engine 24.0.6; after the critic round)
`uv run pytest packages/orchestrator packages/bridge packages/egress-proxy` 119 passed;
`uv run pytest tests/integration/runners` 17 passed, 1 skipped, registries profile up: npm
via verdaccio incl. postinstall refused/approved, pypi via pypiserver, OCI by digest, git by
commit; none/allow/public probes; an `allow` runner cannot reach 1.1.1.1:443/80 or 8.8.8.8:53
by IP (internal network, no host firewall); a portless allowed name is reached on port 8000
through CONNECT; volume survives restart and an update to a new artifact; remove -> trash
verified; real-iptables load of both chains with the apply ack. WS-C4 fixtures in real
runners: `needs-home-dir` (HOME on tmpfs) and `hostile-bridge` (undeclared/oversized/garbage
events and foreign slots refused, flood rate-limited, bridge 11.7 MB RSS). Their install is
a stand-in (dependencies vendored into the local tarball, see below); `fx-hostile`'s 64 MB
limit is OOM-killed by its own 2 MB oversized event, so the test runs it with 160 MB.
**Not run here** (status stays partial): packet probes needing the host rules
(gateway/host IP on 22 and a random port, 169.254.169.254, app/db/orchestrator ports) and
the two-mail-instance `docker stats` record, on the fake VPS (`SELFMCP_TEST_FIREWALL=1`,
`SELFMCP_TEST_HOST_IP`, needs the WS-C2 images and a path unit in the fakevps compose).

## Open handoffs
- WS-C3/WS-C4: a `local` source with a src layout and a path dependency on the connector SDK
  (`../../../packages/connector-sdk` in every fixture's `uv.lock`) does not build in the
  install container; the packager must vendor the SDK and install the project itself.
- WS-C4: raise `fx-hostile` `run.limits.memory_mb` to >= 128.
- deploy/host (WS7): a path unit that runs `docker-user.rules apply` on the state dir.
