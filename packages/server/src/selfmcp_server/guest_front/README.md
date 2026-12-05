# guest_front (M7)

Purpose: the guest MCP endpoint `/s/<link token>` (ARCH §15A, ADR 0088). A guest's AI sees
one space only: a closed tool set, its own instructions and a server-rendered identity line.

Interface:
- Module `selfmcp_server.guest_front`: routes `/s/{rest}` and the path-inserted well-known
  documents (`/.well-known/oauth-protected-resource/s/...`, `oauth-authorization-server`,
  `openid-configuration`). Slots: `guest_auth` (`auth/guest.py`), `link_registry` fallback.
- `gate.py`: resolves the link on every request (unknown/expired/revoked = one 404, unknown
  tokens 10/min per IP -> 429), guest principal from the link (anonymous) or a `smcp_gat_`
  token (login links; owner tokens are ignored), strips `Authorization`/`Cookie`, runs each
  request in a cancel scope registered with the link registry so revoke cuts streams
  (running upstream calls are cancelled by the dispatcher's job hook, ADR 0091/0092).
- `server.py` (`GuestFrontServer`): `GUEST_TOOLS` only; `space_overview`, scoped notes
  (`notes.py`, guest commit author, provenance mark), thread, files, `search_tools`/
  `get_tool`/`call_tool` limited to the link's grants (dispatcher guest path: `$secret`
  pairs, `send` effects become owner drafts the guest cannot approve), `status`, quotas
  (`quota.py`, in-process: alpha runs one worker).
- `sdk.py`: MCP SDK low-level server (modern + legacy initialize), `deps.py`: M7 slot shapes.
- Settings: `SELFMCP_GUEST_STORE=auto|postgres|memory` (memory refused in prod),
  `SELFMCP_GUEST_MAIL_*` (local SMTP relay for sign-in codes).

Never: name repair, existence oracles, owner tools, the link token in any log (`/s/?`).

Test: `uv run pytest packages/server/tests/guest_front -q` (real HTTP + SDK client, local
SMTP sink, IMP-4/5/6/10 in `test_imp_guest_front.py`).
