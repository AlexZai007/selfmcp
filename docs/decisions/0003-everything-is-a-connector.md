# 0003 — Everything is a connector (no special-cased services)

Date: 2026-12-03. Status: accepted by the product owner; design pass after M1, applies from M3/M4. M1 code must not hard-code any service.

## Context
ARCHITECTURE v2 treats Telegram and mail as built-in modules with their own processes (`tg-listener`). The owner's concern: Telegram is just one MCP among many; special-casing it does not scale. Many services need the same things Telegram needs: an interactive login, a persistent session, a background listener, events.

## Decision
1. **One mechanism for every service: the connector.** Telegram, mail, Gemini, GitHub, a user's own script — all are connectors with the same lifecycle (install → configure → authenticate → run → update → remove). Core has no service-specific code. First-party connectors (Telegram, mail) live in `connectors/<name>/` and use only the public connector interface.
2. **Connector manifest** (`selfmcp.connector.yaml`, compatible with the official MCP Registry `server.json` where possible):
   - source: remote URL | npm/PyPI package | Docker image | git repo | local folder;
   - transport: stdio | streamable HTTP;
   - config schema → rendered as a panel form;
   - secret slots → stored in the vault, injected at runtime;
   - auth flow: none | API key | OAuth (SelfMCP as OAuth client) | **interactive steps** (multi-step form: phone → code → 2FA password), driven by the connector itself;
   - run mode: on-demand (start per use, idle-stop) | **service** (always on, e.g. Telegram listener) with resource limits;
   - persistent data volume (sessions, caches);
   - effects per tool (read / write / send) with safe defaults;
   - events the connector can emit (e.g. `message.received`).
3. **Generic interactive setup.** A connector exposes setup steps through MCP elicitation or a reserved `__setup` tool; the panel and the AI client render them the same way. Telegram's login code is just one instance.
4. **Generic event bus.** Service-mode connectors publish events; core routes them to notifications, the call log and (later) automations. No Telegram-specific listener in core.
5. **Sources for adding an MCP** (panel "Add connector" and the `connect` tool):
   - curated catalog (seeded from the official MCP Registry + our reviewed manifests);
   - paste anything: URL, `npx …`/`uvx …` command, Docker image, GitHub repo → SelfMCP infers a manifest and shows it for review;
   - **user MCPs**: a local folder or a repo the user (or their AI) wrote; deployed through the same runner. The AI can scaffold a new connector from a template and install it after owner approval.
   - migration: the installer converts every MCP found in client configs into connector entries automatically.
6. **Same safety for all:** definition hash pinning, unknown effects = send, network isolation per runner, secrets only via slots.

## Consequences
- `tg-listener` becomes the Telegram connector running in service mode; mail becomes a connector with an IMAP-poll service.
- ARCHITECTURE §1, §4, §10 and PLAN M3/M4 must be revised in a design pass with an independent critic before M3 starts.
