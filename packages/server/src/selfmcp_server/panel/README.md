# panel (WS-Panel, M3)

Purpose: the owner panel under `/panel` (ARCH §1.1, §5.4, §7; ADR 0047). Jinja2 + HTMX,
English only: every visible string is in `strings/en.toml` and reaches a page through
`t()` / `tn()` / `label()`. Data from connectors, clients and models is always rendered
inside a `data-v` element, never as panel wording.

Interface:
- `register(ctx)` / `make_register(deps=, settings=)`: mounts the routes; dependencies are
  filled from the app context (auth, connectors, devices, call log, approvals, vault,
  taint) at registration and again at startup. `build_panel(PanelDeps(...))` builds it
  from explicit parts; every dependency is optional and a screen says when one is missing.
- Screens (ADR 0099, 0101): left sidebar Home (dashboard), Inbox (decisions), MCP (hub
  with tabs; Add MCP with the marketplace, `market.py`), Vault (password-manager layout),
  Notes, Skills, Sharing, Settings (left sub-nav: Devices & access, Permissions,
  Security, Notifications & Telegram, Activity log, Backups, Updates, Advanced;
  `core.nav_state`). Charts: `charts.py` + `_chart.html`, server-side SVG. MCP list/detail/Add -> Review/Setup (ADR 0096,
  0098); Devices list and device page with per-device and per-client MCP access
  (`access_ui`, rules in `modules/permissions/access`); Skills read-only. Sign-in
  `/panel/login` = password + authenticator code (unlocks a locked vault with the same
  password, ADR 0098); passkey sign-in is `/i/login`. One stylesheet, light and dark.
- `core.Panel`: session lookup, CSRF + `Origin` + `Sec-Fetch-Site` on every POST, strict
  CSP, and `confirm(rq, action, target, run=...)`: the action is parked behind an
  `ApprovalService` challenge and runs only after a passkey or a typed code: drafts,
  installs, updates, notify sinks, a new push browser, devices, longer vault timers;
  passkey only (`require_passkey`): effects, wider access, untaint, revoke-all.
- `push`: Web Push sink (RFC 8291 + 8292 on `cryptography` + `httpx`): `PushService`,
  `WebPushSink`, `attach(notify, service)`; endpoints limited to browser vendors' hosts.
- Ports in `deps.py`, adapters in `adapters.py`; `SELFMCP_PANEL_{ENABLED,PUSH,...}`.

Test: `uv run pytest packages/server/tests/panel -q` (browser test needs
`make playwright-install`; `SELFMCP_PANEL_SHOTS=<dir>` keeps screenshots).
