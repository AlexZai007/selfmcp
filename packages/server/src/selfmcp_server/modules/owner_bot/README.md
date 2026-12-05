# modules/owner_bot (ADR 0102)

Purpose: the owner's own Telegram bot pushes what waits in the Inbox and lets him approve
or reject with signed, single-use, 10-minute buttons, where he chose "Telegram is enough".

Interface (slot `owner_bot` = `OwnerBot`):
- `connect(token)` (getMe, token to the vault), `new_code()` / `shown_code()`,
  `disconnect()`, `set_classes({class: "telegram"|"factor"})`, `test()`, `view()`.
- Loop: `start()` / `stop()` (app process only; not with fakes); parts `poll_once()`
  (getUpdates: binding, `/pending`, buttons) and `scan_once()` (push new items, close
  decided ones, retire expired buttons). `decide(item_id, op)` for one item.
- `items.Sources`: pending items via the approvals subjects + Inbox notices/questions;
  `render_pending` = the approve page's rows as plain text, never a secret.
- `state.py`: `<data>/panel/telegram.json` (0600), classes and defaults (`vault_edit`,
  `permissions` keep the factor). `tokens.py`: token in the vault, slot
  `selfmcp.telegram/bot_token` (memory with fakes).
- `botapi.py`: direct HTTPS to api.telegram.org (the app has outbound internet; long
  polling, no webhook). `SELFMCP_TELEGRAM_API_BASE` = loopback fake only;
  `SELFMCP_TELEGRAM_ENABLED=0` turns the module off.
- Decisions: `Approvals.grant_by_bot` (only `BOT_ACTIONS`) -> the subject decides as on
  `/i/<id>`; activity row family/via `telegram`.
- Key: `selfmcp/telegram/v1` from `server.key`, derived on first use, never at setup:
  the worker (uid 10002, ADR 0051 #5) cannot read the key and must still start.
- Panel: Settings -> Notifications & Telegram (`panel/routes/telegram.py`).

Test: `uv run pytest -q packages/server/tests/owner_bot packages/server/tests/panel/test_telegram_0102.py`
