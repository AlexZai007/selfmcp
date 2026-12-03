# 0032 — Hub ↔ runner path, F7 alias, connectors on the fake VPS

Date: 2026-12-03. Status: accepted. Closes the open part of ADR 0030 (hub ↔ runner path,
F7) and the WS-C2 open items (host-rule probes, mail ×2 `docker stats`).

## Context
After M2a integration, connector instances existed only in the connector registry: the
orchestrator was reachable through its client (WS-C2) but nothing in the server used it,
the gateway did not serve connector tools, `upstream add-remote` still wrote a bare M1
upstream, and no connector had run inside a runner on the fake VPS.

## Decisions
1. **Lifecycle adapter** (`connectors/runner.py::RunnerOrchestrator`) implements the
   `Orchestrator` port over `OrchestratorClient` + `BridgeClient`:
   - `install` builds an `InstallSpec` from the manifest (npm, pypi, git, oci, local;
     `dockerfile` stays refused until M4), waits on `install_status`, and keeps
     `pin → {artifact, image}` in `<data>/connectors/artifacts.json` (0600, atomic).
   - The first build sets the approved pin (`<source>+lock:<sha>`). Owner uploads do not
     pre-pin; the local tarball is checked against `source.sha256` when one is given.
   - `start`/`ensure` answer 409 when the running spec differs (new config or secrets),
     and the adapter then calls `restart`.
   - A fresh runner reports `running` before its bridge socket exists. The adapter polls
     `/healthz` (up to 20 s) before `initialize` + `notifications/initialized`, once per
     child process (app token). A vanished runner is started again once per call.
   - Event cursors are `"<sha256(token)[:12]>:<seq>"`. A new child process resets the
     cursor, because the bridge counter restarts.
   - `trash_volumes` raises unless the orchestrator verified every volume move.
2. **Serving.** `connectors/hub.py::ConnectorHub` builds one `ConnectorInstanceProvider`
   per instance (`RunnerTools` for runners, `RemoteUpstream` for remote manifests).
   - The gateway takes extra provider sources through `AppContext.add_provider_source`.
   - `GatewayRegistry.sync` no longer writes `upstream.state` for `kind == "connector"`:
     that column is the instance state.
   - The hub reconciles every 3 s, so instances installed by the CLI process appear
     without a restart. It re-syncs the catalog when `(state, manifest hash, artifact)`
     changes.
3. **One consumer.** `AppContext.process` is `"app"` or `"worker"`. The event pump and
   the hub start only in the app; before this, app and worker both pumped events, so
   every event was stored twice and fired its rules twice.
4. **F7 alias.** With the connectors module present, `selfmcp upstream add-remote` builds
   a remote manifest (`remote-<ns>`, `streamable-http`, `header_N` slots injected as
   headers), installs it as an owner paste and binds the header values as secrets. The
   URL must be https and public (the review policy); M1 behaviour stays without the module.
5. **Local sources.** `tools/pack_connector.py` packs a connector, the SDK and its locked
   dependencies (wheels unpacked, empty `requirements.txt`) into a deterministic tarball,
   so the install container builds offline. `LocalSources` refuses paths outside its root
   and caps a tarball at 20 MB, because the orchestrator holds it base64 in memory.
6. **Deploy.** Connectors are an opt-in compose profile:
   - The `orchestrator` service runs from the app image (`selfmcp-orchestrator`), as root
     with the Docker socket, read-only, `cap_drop: ALL`, `mem_limit: 192m`.
   - The `bridge-sockets` volume is mounted read-only into app and worker.
   - The orchestrator creates the egress proxy and its network itself.
   - With `connectors: true` the installer writes `SELFMCP_ORCH_TOKEN` and the image refs
     and sets `SELFMCP_ORCH_FIREWALL=host`. It also installs `selfmcp-runner-fw`: a 1 s
     loop that applies `docker-user.rules` when `*.rules` change. A loop, not a path
     unit, because the ack files in the same directory would retrigger a path unit.
   - The budget test keeps 1100 MB for the always-on services and allows 1300 MB with
     the connectors profile. Runners have their own budget (`SELFMCP_SERVICE_BUDGET_MB`).
7. **SDK bridge client ignores proxies.** Runners with egress get `HTTP(S)_PROXY` and an
   empty `NO_PROXY`. Without this fix urllib sent `emit` to the egress proxy, which
   refuses loopback, so an `allow` connector (mail) could never emit events.
8. **CLI.** `selfmcp connector install <manifest> --ns --config K=V --secret SLOT` (an
   owner upload) and `selfmcp connector rule-add <instance> <type>`. Binding an optional
   secret on a running service restarts it with the new spec.

## Results (fake VPS, Docker 29, 2 GB cap, `make fakevps-e2e`: 15 passed)
- The echo fixture is started on demand by an MCP `call_tool` through the front, gateway
  and hub. Mail ×2 runs against GreenMail through the egress proxy with verified TLS.
  `mail.received` reaches only the rule bound to `u_mail1`, and the subject is not in the
  notification. With event-burst ×2 only the bound instance notifies.
- The multi-step login (phone → code → password) works through `/c/<id>/setup` with the
  owner password and TOTP. None of the answers appears in the app or orchestrator logs.
- Packet probes from a runner network, using the runner's resolver and the host firewall:
  - **open:** only the egress proxy;
  - **refused (all time out):** gateway ports 22/8000/random, the host IP (22, 443), app,
    db, orchestrator, another runner, `169.254.169.254`, `1.1.1.1`, `8.8.8.8:53`;
  - **DNS:** does not resolve;
  - **proxy CONNECT:** 200 for the allowed mail host, 403 for others and for metadata.
- Bridge socket: each runner mounts only its own subpath. The app needs the token, and
  the app mount is read-only.
- Memory with mail ×2 + login running (`docker stats`; RSS from `docker top`):

| Container | cgroup usage / limit | Note |
|---|---|---|
| `selfmcp-run-u_mail1`, `u_mail2` | 63.6 / 64.7 MiB of 128 MiB | bridge 11.6 MiB RSS + mail 74 MiB RSS |
| `selfmcp-run-u_login` (on-demand) | 58.9 MiB of 96 MiB | bridge 11.6 MiB RSS |
| `selfmcp-egress-proxy` | 16.0 MiB of 48 MiB | |
| orchestrator | 137 MiB of 192 MiB | 72 MiB idle at start; was OOM-killed at 96m by a 10 MB local install |
| app / worker / postgres / caddy | 136 / 120 / 80 / 42 MiB | |
| whole fake VPS | 1.41 GiB of 2 GiB | includes test-only GreenMail (82) and remote fixture (82) |

## Open
- ~~Argon2 memory cost (256 MiB) does not fit next to the running app~~ — resolved in
  ADR 0033 (login hash m = 64 MiB, t = 4; the e2e override is removed).
- The orchestrator logs every Docker API request at INFO. The server now sets `httpx`
  to WARNING when connectors run.
