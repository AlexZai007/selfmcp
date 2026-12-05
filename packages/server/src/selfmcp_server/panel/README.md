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
- Screens: Home `/panel/`, Inbox (drafts, questions, update proposals, effects review,
  notices; `catalog.hold` -> release, bulk effects, ADR 0059), MCP (list, detail, Add MCP
  -> Review, Setup; ADR 0096, 0098), Notes link, Share (M7 spaces and guest links over
  `routes.share.SpacesAdmin`, token shown once, ADR 0089), Activity, Devices ("Move to the
  server", ADR 0085), Updates, Backups (M6), Advanced (Security: passkeys and codes for
  vault actions, ADR 0095). Sign-in `/panel/login` = password +
  authenticator code (also unlocks a locked vault with the same password, ADR 0098);
  passkey sign-in is `/i/login`, same session cookie.
- `core.Panel`: session lookup, CSRF + `Origin` + `Sec-Fetch-Site` on every POST, strict
  CSP, and `confirm(rq, action, target, run=...)`: the action is parked behind an
  `ApprovalService` challenge and runs only after a passkey or a typed code: drafts,
  installs, updates, notify sinks, a new push browser, devices, longer vault timers;
  passkey only (`require_passkey`): effects, wider access, untaint, revoke-all.
- `push`: Web Push sink (RFC 8291 + 8292 on `cryptography` + `httpx`): `PushService`,
  `WebPushSink`, `attach(notify, service)`; endpoints limited to browser vendors' hosts.
- Ports in `deps.py`, adapters in `adapters.py`; `SELFMCP_PANEL_{ENABLED,PUSH,...}`.

Test:
- `uv run pytest packages/server/tests/panel -q` (the browser test needs
  `make playwright-install`; `SELFMCP_PANEL_SHOTS=<dir>` keeps screenshots).
