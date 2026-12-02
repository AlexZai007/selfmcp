# 0020 — Resolution of the ARCHITECTURE v3 critique

Date: 2026-12-03. Status: accepted. Input: [critique-v3](../archive/critique-v3.md) (41 items, required by ADR 0003 before connector code). Amends ADR 0017 (manifest, trust, bridge, setup, events, notify), ADR 0018 (permission subjects, devices, consent) and ADR 0019 (M2 split). Touches ARCH §3.3, §3.5, §4.1–4.15, §5.1–5.6, §6.3, §6.5, §7.1, §7.3, §8.2, §13.5, §15A.3, §16, §18–22 and PLAN M2–M5.

## Context
The critique found that v3 let a connector claim first-party trust, trusted a bridge running inside the connector's own container, gave the model an outbound-request primitive through `connect`, and let the model bind secrets of its choice. It also found that devices and "verified" clients were used as permission subjects although neither proves who the user is, and that M2 was too large to review well. The PLAN named the critique `docs/critique-v3.md`; it lives in `docs/archive/critique-v3.md`, and PLAN now points there.

## Decisions
A = accepted as proposed, A* = accepted in a variant (stated), P = partly accepted. No item is rejected.

| # | Sev. | Decision | What changes |
|---|---|---|---|
| 1 | High | A | `supersedes` + `account_kind` manifest fields; `infer` matches data, not names. F6 grep extended to `selfmcp_core/connectors`, `selfmcp_server/connectors`, installer `src/`. |
| 2 | Crit | A | Trust levels `first_party/curated/community/user/ai` derived from the source (image path + release digest); any trust key in a manifest is rejected; only first_party/curated get pre-filled effects and honoured hints (ARCH §4.4a). |
| 3 | High | A | Hints from lower trust are review proposals, off by default; `cold_start_pin` first_party/curated only, max 2 per instance; `sensitive_output` raise-only; `timeout_s` cap 15 min; unreviewed tags half weight; instance title on hits and drafts. |
| 4 | Low | A | Fixed with #39. |
| 5 | High | A* | Connector (manifest, artifact, trust) vs instance (`upstream` row) in the WS-C0 contract; `instances: single|multiple`. Variant: one container per mail instance with a measured budget; one process for several accounts is rejected because it breaks isolation between mailboxes. |
| 6 | High | A* | Required secret slots always collected. Variant chosen: `auth` is a list of alternatives with `when` conditions over config (not OAuth inside `__setup`), because core already owns the upstream OAuth client and its "connected as" check (S14) and tokens stay out of connector code. |
| 7 | High | A | `allow`: no DNS, CIDRs as `DOCKER-USER` rules (any protocol, v4+v6), names only through a resolving CONNECT/SNI proxy, `{config.x}` hosts allowed and widening goes through review. `public` keeps DNS: it already has unrestricted egress, so DNS adds no channel. Probes for DNS and raw TCP. |
| 8 | Med | A | Per-instance lock; stop before start, never overlap; auth key only in the vault, update state in the volume. |
| 9 | High | P | Accepted: `HOME=/tmp/home`, `run.tmpfs_mb` (cap 256), `source.install_scripts` review item (never for `ai`), bin choice, synthetic postinstall/HOME fixtures in M2a. Moved: the 10 real npm/PyPI packages check goes to M4 with the curated catalog, because vendoring real packages is catalog work, not core work. |
| 10 | Crit | A | Bridge declared untrusted; the app re-validates types, sizes, rates, caps, timeouts, output-slot keys, reserved names. Bridge as separate uid parent (defence in depth). Hostile-bridge fixture. |
| 11 | High | A* | Option (b) chosen: bridge on a Unix socket in a per-instance `subpath` of one named volume; the app is on no runner network. Option (a) rejected: it depends on host firewall rules we do not control in Local mode (Docker Desktop VM) and keeps a network path. Requires Docker Engine ≥ 26 (provisioner check, ARCH R33). |
| 12 | Crit | A | Inference from the model channel is offline (parsing, curated catalog, cached registry snapshot); probes run only on the owner's review screen. Test: zero outbound requests. |
| 13 | Crit | A | Secrets from the model channel are dropped, never vaulted or bound; owner-channel values may pre-fill slots with their origin shown. |
| 14 | High | A | Closed launcher grammar; `docker run` option allow-list; secret detection by value (userinfo, Bearer, prefixes, entropy ≥ 20). |
| 15 | Crit | A | Scaffold writes count as `send` under taint; `connectors_test` with no network and quotas; no install scripts or Dockerfiles for `ai` sources; the whole scaffold toolset moves to M4 (#38). |
| 16 | Med | A | For networked `community/user/ai` instances every call is a draft while tainted; review warns that read labels are not enforced. |
| 17 | Crit | A | Core-drawn frame, block list, `help_hosts`, sensitive steps only for `interactive`; phishing fixture. |
| 18 | High | A | Setup answers (TTL 24 h) and outputs (permanent) registered with the scrubber per instance; runner logs scrubbed before persistence. |
| 19 | High | A | Output slots only into fresh core-created items; vaultd enforces; flipping `output` is an update proposal. |
| 20 | High | A | Upstream elicitations go to the Inbox only, both modes (stricter than proposed for URL mode); relay only for first_party/curated with an owner toggle; never labelled "via SelfMCP". |
| 21 | Low | A | "Started by <client> on <device> at <time>" on the setup page; guests get "unavailable". |
| 22 | High | A | Rules bound to instance + type; core-templated text, URLs not linked. |
| 23 | High | A | Core caps per instance: 20/s, 5,000 rows, 20 MB, then `degraded` + one notification. |
| 24 | High | A | Notify sink opt-in per instance with a warning; previews off by default (pre-checked only for first_party sinks). |
| 25 | High | A | Bot bound by a one-time `/start <code>` within 10 min; id stored as a secret output. |
| 26 | Low | A | `events_recent`, `connect`, `connectors_*`, device APIs never on the guest surface or federation delegation. |
| 27 | High | P | Accepted: "official app" label that only changes colour, start-it-yourself line, IP country + User-Agent, **Read-only pre-selected for every connection**. Variant: the proposed "state older than 10 min" test cannot be checked by us (the client owns `state`), so the consent page itself expires 10 min after opening. The device line is dropped from the wording (devices prove nothing, #28). Read-only default deviates from REQ "immediately gets" → ARCH §22 D9, owner may override (PLAN B9). |
| 28 | High | A | Devices are not permission subjects in alpha; ids everywhere; picker has no default. |
| 29 | High | A | `account_surface` device kind for claude.ai with `unknown` applicability; `clientInfo` hint only; WS-V item added. |
| 30 | Med | A | Helper token only via owner-auth flows, exactly `device:facts`; `mcp` excludes it; endpoint refuses other scope sets. |
| 31 | Med | A | Client = device × OAuth `client_id`; a second consent warns and lists, never revokes. |
| 32 | Med | A | WS-V item (B2); "trust this connection as Codex" binds a connection id. |
| 33 | Med | A | Guest/owner cross-front cases added to IMP-4/7/10 on fakes in M2a. |
| 34 | Med | A | Bridge RSS measured in M2a; static binary if > 15 MB. |
| 35 | Low | A | Volume copy + verify, then remove; dialog states the 30-day plaintext retention. |
| 36 | Med | A | `connect` drafts 10/h per connection, install queue 3, `connectors_test` 10/h. |
| 37 | Med | A | Owner-blocked parts listed under M2a/M2b acceptance (Windows, real elicitation clients, Telethon); Codex helper hook moved to M5 and marked blocked on B3. |
| 38 | High | A | M2a (identity + connector core + mail), M2b (Telegram, notify, Inbox relay, export); scaffold tools, Dockerfile builds, third-party OCI, `pnpm dlx`/`bunx`/`pipx` → M4; device helper → M5. Each critical item has one owning workstream. |
| 39 | Med | A | §6.5 service class under the server key, §6.3 absolute limit on (30 d), §5.4 Q5 answered — aligned with ADR 0002. |
| 40 | Low | A | Whole `__*` prefix reserved; tools `__setup/__health/__notify`; bridge messages `emit/secret_update`. |
| 41 | Low | A | Resolved by #28: subjects are principal ids, connection ids, verified families. |

## Why
Every Critical item had the same root: a value controlled by the connector or the model was treated as if core had produced it. The fixes make trust, identity, network reach and secret binding come only from things core or the owner controls (the image digest, the credential, the owner session, firewall rules outside the container). Splitting M2 puts each of those controls in one workstream with one named test, so the riskiest code gets reviewed as a unit.
