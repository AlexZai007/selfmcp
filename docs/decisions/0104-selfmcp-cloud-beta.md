# 0104 — SelfMCP Cloud beta: many tenant stacks on one host behind one front

Date: 2026-12-06. Status: accepted (beta). Touches REQUIREMENTS "Managed hosting",
ARCH §1.3, `packages/cloud`, `deploy/cloud/`, `deploy/images/{cloud,front-caddy}.Dockerfile`,
the runner firewall scripts, the server (`/_cloud/usage`, `SELFMCP_CONNECTORS_MAX_INSTANCES`).
Reads ADR 0070, 0074-0076, 0095-0103, 0105 (collector), 0106 (release feed).

## Context
Invited testers should get their own SelfMCP without a VPS. The #1 principle (the owner's
data is theirs) must still hold per tester, and one small server (2 vCPU, 4 GB) has to
carry the owner plus two or three testers.

## Decisions
1. **One full stack per tenant**, the same `deploy/compose.yaml` + vaultd overlays + a
   generated `compose.tenant.yaml`, compose project `smt-<name>`, folder
   `/opt/selfmcp-cloud/tenants/<name>`. No shared database, vault, volumes or networks;
   each tenant has its own secrets (generated per tenant). The tenant's app listens only on
   `127.0.0.1:<port>`. The owner's existing install is **adopted** in place as a tenant.
2. **Front proxy**: one Caddy (`selfmcp-cloud` project, host network) owns 80/443 and routes
   by host name to `127.0.0.1:<port>`, rewriting Host to the tenant's own URL. TLS is
   on-demand with an `ask` endpoint that approves only recorded hosts; per-IP rate limits
   (caddy-ratelimit plugin). Tenant stacks run without their own Caddy.
3. **Control plane**: `web` (landing, sign-up, owner console, TLS ask; no Docker socket,
   read-only, non-root) and `provisioner` (the only part with `docker.sock`; a token API on
   an internal network, acts only on recorded tenant folders and an allow-listed adopt
   folder). State in SQLite. Console sign-in: password (Argon2id) + TOTP, one-time setup
   link from the host; sessions + CSRF.
4. **Sign-up**: invite code (single or multi use, expiry, note, revocable; only a hash is
   stored) → name (DNS label rules, reserved list) → live progress → a one-time owner setup
   link to the tenant's own origin (`/_cloud/welcome/#t=…`, token in the fragment). That
   page calls the server's `/setup/api` (ADR 0071) directly, so the tester's password and
   TOTP never pass through the control plane.
5. **Resources**: lean memory limits per service, CPU and pid caps, runner idle stop and a
   service budget, `SELFMCP_CONNECTORS_MAX_INSTANCES` (server-enforced). A host guard
   refuses new tenants when available memory is short and says so on the sign-up page.
   Disk use per tenant is measured and shown; it is not enforced in the beta.
6. **Delete never removes data outright**: stop, archive every volume to
   `/opt/selfmcp-cloud/trash/<name>-<stamp>/` (verified read-back), then remove the
   volumes; purge is a separate explicit console action with the name typed again.
7. **Updates**: the host's `release.env` names the images (from ADR 0106's feed or a local
   build). Roll out one tenant at a time, testers first, the owner last: set images,
   `up -d`, health check, restore the old `.env` on failure and stop the rollout.
8. **Telemetry**: tenant stacks send the heartbeat (ADR 0105) as `cloud-tenant` to the
   host's collector, which runs in the same cloud project; the dashboard sits behind the
   console sign-in (proxy header secret).
9. **Console numbers come from the host, not from private data**: docker stats/df, health,
   and `/_cloud/usage` (counts only: MCP servers, calls 24h/10m, last call time, owner
   exists), guarded by a per-tenant token and blocked at the front.

## Threat notes
- **Host admin**: can read every tenant's data at rest except vault secrets (sealed by
  vaultd, ADR 0049). The sign-up page says so plainly.
- **Tenant to tenant**: separate networks and volumes; apps reach other tenants only via the
  public front like anyone else; loopback ports are not reachable from containers. The e2e
  checks addresses, ports, names, networks and mounts.
- **Residual risk**: each tenant's orchestrator holds the Docker socket (ADR 0032), so a
  compromise of one orchestrator is a host compromise. It runs no tenant code and only
  takes requests from its own stack; moving runners to a shared, narrower launcher is
  future work before an open beta.
- **Control plane**: the web part has no socket; the provisioner validates names, ports and
  folders and is reachable only on the internal cloud network with a token.

## Why
Full stacks reuse everything already tested (installer layout, updater ideas, vault) and
keep the principle intact per tenant at the cost of ~600-900 MB each, which fits the beta.
