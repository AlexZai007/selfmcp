# 0017 — Connector model (design of ADR 0003)

Date: 2026-12-03. Status: accepted as design (ARCHITECTURE v3 §4); an independent critique runs first in M2 (PLAN M2 WS-C8). Amended by [ADR 0020](0020-critique-v3-resolution.md). Touches ARCH §1, §2, §3.2–3.5, §4, §7.1, §7.3, §10, §12, §13.5, §16, §22 D8.

## Context
ADR 0003 (owner) makes every service a connector and removes service-specific code from core, but leaves the mechanics open: manifest shape, compatibility with the MCP Registry, how interactive logins work across clients, how service connectors emit events, and where secrets produced at login go. Facts checked on 2026-12-03: the latest `server.json` schema is 2025-12-11 (ARCH F17); the 2026-07-28 spec forbids secrets in form-mode elicitation and delivers elicitation through `InputRequiredResult` (F18); Claude Code declares form + URL elicitation, Codex and claude.ai support is unverified (F19).

## Decisions
1. **One manifest** `selfmcp.connector.yaml` (`schema: selfmcp.connector/v1`) for every source: remote, npm, pypi, oci, git (commit-pinned), local folder; AI-scaffolded connectors are local sources. Unknown keys are rejected.
2. **`server.json` mapping both ways** (`selfmcp_core.connectors.serverjson`). SelfMCP-only fields (effects, run mode, events, volumes, network, auth, placement) are exported under `_meta["io.modelcontextprotocol.registry/publisher-provided"]["io.github.<org>.selfmcp/connector"]`, the only place the registry allows publisher data. `nuget`, `cargo`, `mcpb` are shown as unsupported in alpha.
3. **Setup is connector-driven, rendered by core.** Connectors implement a reserved `__setup` tool returning steps in the elicitation form subset (+ `format: password`). Core renders every step on one panel page `/c/<id>/setup`. AI clients get that page as URL-mode elicitation where declared, otherwise as a plain link. Sensitive steps are never sent as form-mode elicitation (spec MUST NOT). Reserved tools (`__setup`, `__health`, `__notify`, `__secret_update`) are never catalogued or client-callable.
4. **Secret outputs.** Secrets created by a connector (Telegram session) are returned in the setup result and stored by core in the vault (`service` class, server key per ADR 0002 Q1). Volumes never hold secrets.
5. **Run modes** `on_demand` (default) and `service` (always on, declared limits, total service budget cap). Only service connectors may emit events.
6. **Events go out through the bridge, pulled by core.** The connector POSTs to its bridge on loopback; the app long-polls each bridge. No route from runners to core is added. Events are validated against the manifest, stamped with `source = connector:<id>`, and never carry a principal.
7. **Notify sinks** replace the special-cased Telegram bot: any connector with `provides: notify` gets `__notify(title, preview, deep_link)`; approvals still need the passkey page.
8. **Generic replacements for Telegram/mail special cases:** `cold_start_pin`, `sensitive_output` (taint), `deny_values` (connector-enforced), `secret_args` are manifest hints. `tg-listener`, `modules/telegram`, `modules/mail`, `tg_*`/`mail_*` tables are removed from the design; Telegram and mail live in `connectors/<id>/` and may import only `selfmcp-connector-sdk` and `mcp`.
9. **One inference engine** (`selfmcp_core.connectors.infer`, pure Python) serves "paste anything", the `connect` tool and client-config migration in the installer. Deterministic: curated → official registry → heuristics; no LLM needed. Every result goes to an owner review screen; nothing installs without a fresh passkey.
10. **Pinning**: artifact pin (lockfile/digest/commit/tarball hash) + manifest hash + per-tool `def_hash`. Any change is an update proposal approved by the owner. Third-party connectors never auto-update in alpha.
11. **User and AI connectors** use the same isolation; egress defaults to `none`; `connectors_install` is a send-effect draft showing the full diff; Dockerfile builds need explicit approval.

## Why
One mechanism keeps core small and makes every service testable with fixture connectors and no real accounts. The setup split follows the spec's security rules and works in clients without elicitation. Pull-based events keep the runner network one-way. Using the registry's own extension slot keeps manifests publishable without forking the format.
