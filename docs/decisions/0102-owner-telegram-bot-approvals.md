# 0102 — Approve Inbox items from the owner's own Telegram bot

Date: 2026-12-05. Status: accepted. Touches REQUIREMENTS (hard requirement 4), ARCH §7.1,
§7.3; packages `core` (approvals contract: method `telegram`, `BOT_ACTIONS`; outbox
`Approval.method`; `m3_fakes.FakeApprovals.grant_by_bot`), `server` (new
`modules/owner_bot`, `Approvals.grant_by_bot`, vault reveal decide, `ServerKey.derive`,
slot `owner_bot`, panel Settings tab "Notifications & Telegram").

## Context
The owner wants to approve what waits in his Inbox (send drafts, guest drafts, vault
reveals, MCP install/update/remove, wider network access, note deletes, vault edits,
errors that need action) from Telegram, without opening the panel. Until now the only
Telegram path was the Telegram connector's notification bot (ADR 0035): it needs the
user-account connector and only deep-links to the approve page; ARCH §7.1 said no button
press is a proof. Principle #1 (ADR 0096): the simple default wins, the safe option is a
setting.

## Decision
1. **A core module, not a connector.** `modules/owner_bot` runs the owner's own bot (token
   from @BotFather) inside the app process. The token is a `service` vault item bound to
   the slot `bot_token` of the pseudo-upstream `selfmcp.telegram` (works while the vault is
   locked, never in a file or log). State (bound chat, offset, choices, pushed messages,
   button refs) is `<data>/panel/telegram.json`, 0600.
2. **Network: direct, long polling.** The app container is on the `edge` network, which
   has outbound internet; the egress proxy and runner firewall apply to connector runners
   only. `getUpdates` with a 25 s timeout, HTTPS to `api.telegram.org` with normal DNS and
   certificate checks. No webhook, no inbound port. One poller (app process, never the
   worker). `SELFMCP_TELEGRAM_API_BASE` may point only at loopback HTTP (tests).
3. **Binding.** Connect = paste the token (checked with `getMe`) behind a passkey or code
   (`permissions.lower`, target `telegram`), then a one-time 8-character code (10 min, hash
   stored, wrong codes counted per sender, 5 = ignored) sent as `/start <code>` from a
   private chat (deep link `t.me/<bot>?start=<code>`). Bare `/start`, groups, channels,
   bots and every other chat are ignored. A new code (another chat) needs the factor too.
4. **Push.** Every 3 s the bot lists what waits: outbox drafts, connector review drafts,
   update proposals, owner requests (`a_…`), vault reveal requests (`r_…`) through the
   approvals module's subjects, plus Inbox notices and questions. Text = what the approve
   page shows (core title, "Asked by", scrubbed and clipped rows, model-written arguments
   as `arg:` rows, warning, one consequence line), plain text, no markup. Items the owner's
   Permissions allow without asking are never created, so they never reach the bot. A
   reveal's value goes only to the AI that asked (`vault_reveal` with `request_id`).
5. **Buttons.** Approve / Reject (callback) + Open in panel (URL, only for a public https
   server; otherwise the link is in the text). Notices get Dismiss; questions only the
   link. Callback data `op|ref|exp|mac`: random ref (maps to the item in the state file),
   expiry 10 min, HMAC-SHA256 (first 16 bytes) under `ServerKey.derive("selfmcp/telegram/v1")`
   over op, ref, expiry, bound chat and bot id; a ref is used once (marked before acting).
   A callback from another user or chat is ignored without an answer. Expired buttons are
   replaced by "Open in panel"; `/pending` sends every waiting item again with fresh ones.
   An item decided elsewhere is edited to "No longer waiting".
6. **Per class, owner's choice** (Settings -> Notifications & Telegram): send, reveal,
   mcp, notes, vault_edit, permissions. Default "Telegram is enough" for all except
   `vault_edit` and `permissions` ("Needs passkey or code": the bot shows the item, offers
   Reject and Open in panel). Changing a class to "Telegram is enough" needs a factor;
   back is free. Kept in the bot's own file (the Permissions form rebuilds its policy and
   would drop an unknown field); conceptually the Telegram column of Permissions.
7. **Decision path.** `Approvals.grant_by_bot(action, target)` writes an already-verified
   challenge with method `telegram` and returns a normal single-use token, only for
   `BOT_ACTIONS` (sends, MCP install/update/remove, egress widen, note delete, vault
   reveal/TOTP/edit/delete, permissions.lower); passkeys, TOTP, vault policy/bind, wider
   connection scopes, export, federation and devices stay factor-only. The subject decides
   as on `/i/<id>` (outbox consumes the token itself). A vault reveal never sends this
   token to vaultd: the vault module asks without a proof, which vaultd answers only while
   `reveal_open` is on; otherwise the bot says "needs your passkey or a code".
8. **Audit.** Every decision is a `tool_call` row: family `telegram`, via `telegram`, tool
   `Approved|Rejected|Dismissed via Telegram: <action>`, item id in `draft_id` (Activity
   links it); actors in module audits read `owner:telegram`.

## Why
- The owner asked for it, and it is his choice per class; the floors stay: guests never,
  everything logged, no secret on Telegram, vaultd keeps the final say on personal values,
  lowering protection and vault edits keep the factor by default.
- Signed, chat-bound, single-use, short-lived buttons make a leaked message or a replayed
  callback useless; a bot in another chat or a stolen token alone cannot approve (the chat
  must match and the MAC key never leaves the server).
- Long polling needs no public port and works in Local mode too.
- A core module keeps it independent of the Telegram user-account connector. It is a
  deliberate exception to ADR 0020 #1 (no service names in core), like Web Push: an owner
  approval channel, not a service the AI uses; it lives in `modules/owner_bot` only and
  the scanned core directories stay free of service names.

## Tests
`packages/server/tests/owner_bot/test_owner_bot.py` (fake Bot API: binding, private chat
only, wrong-code lockout, code expiry, push, approve, reject, replay, wrong user and chat,
forged and expired buttons, `/pending`, decided elsewhere, notes request, notice dismiss,
vault edit needs the factor, reveal value never on Telegram, disconnect),
`tests/panel/test_telegram_0102.py`, `tests/approvals/test_service.py::
test_grant_by_bot_only_for_bot_actions_and_single_use`. Live: no bot token in the project;
the owner follows the three steps in the panel.
