# mcp_front (WS1)

Purpose: the `/mcp` endpoint (ARCH §3.1, §3.3). One server for both protocol eras: modern
2026-07-28 (stateless, `server/discover`, `subscriptions/listen`) and legacy `initialize`
sessions. Only `sdk_adapter.py` touches MCP SDK internals.

Interface: `register(ctx)` mounts `/mcp` (bearer auth via slot `token_verifier`; the
principal is `AccessToken.claims["principal"]` or `verifier.principal_from_token`).
- 7 service tools exactly as ARCH §3.3 (`service_tools.py`); `search_tools` carries the map.
- Per-principal `tools/list` and instructions from tiering; budgets claude-code 4000,
  codex 6000, claude-web 12000, other 8000; headline <= 512 chars with the 4 rules.
- `call_tool` is forgiving (`normalize.py`): JSON-string or flattened args, name aliases,
  native/prefixed/typo names, type coercion; errors are `isError` with candidates or a
  first line saying what to change. Unlisted direct calls are routed (`via=direct_unlisted`).
- `client_detect.py`: family/mode from OAuth client, then clientInfo (never overrides the
  credential's family). `overview.py`: server-rendered identity line (ADR 0004).
- `list_changed`: `catalog_changed` on the EventBus -> modern listeners and legacy sessions.
- Resource `self://catalog` (markdown list). `testing.py`: token-map verifier, uvicorn, clients.
- M4 (ADR 0053, `modules/skills/front.py`): prompts (`/self:profile`, `/self:<skill>`),
  `self://profile` + `skill://` resources, `skills/list`/`skills/get` and the extension
  capability; `get_skill`/`overview` apply "hide when not applicable" for the device.
- WS-C6 (ADR 0024): every list, hint, search hit, map and `get_tool` passes `tiering.visibility
  .can_see` (F1); `connect` hands pasted text to slot `connectors` (`ConnectService`, offline,
  never echoed; F12); `CallContext.device` comes from slot `devices` by id (F8).
- A result with `input_required` (a permitted connector question, ADR 0044) is asked at the
  client: `InputRequiredResult` + retry (2026-07-28) or `elicitation/create` during the call;
  the answer goes back as `CallContext.input_response`. No form elicitation = Inbox notice.
Settings: `SELFMCP_FRONT_*` (path, allowed hosts/origins, anonymous dev mode).
Test: `uv run pytest packages/server/tests/mcp_front -q` (real HTTP, both eras);
`uv run pytest tests/integration -m "m1 and front" -q` with the test DB.
