# 0035 — WS-Notify: notify sinks, `__notify`, bot binding

Date: 2026-12-03. Status: accepted. Touches ARCH §4.9, §4.15, §7.1, §7.3; PLAN M2b
WS-Notify. Applies ADR 0020 #22, #24, #25, #40. Number taken in parallel with the other
M2b workstreams; the integrator renumbers on a clash.

## Context
M2a delivered owner notices to one built-in log sink. M2b adds connector sinks: any
instance with `provides: notify` may receive `__notify`. A sink is a third-party service
that learns when the owner has drafts, so every rule about what it may see has to sit in
core, in one place, and be testable without Telegram.

## Decisions
1. **One service decides.** `connectors/notify.NotifyService` is the only caller of
   `__notify`. A sink is used only when the instance is enabled by the owner, in a serving
   state, and its *approved* manifest still declares `provides: notify` (re-read on every
   delivery, so an update that drops it ends delivery).
2. **Opt-in with the warning.** `enable(..., accept_warning=True)` is the owner's
   confirmation of the fixed warning text; without it nothing is stored. Enable, disable
   and preview changes are audited (`notify.*`).
3. **Previews.** Default on only for `first_party`, off for everything else; the owner
   may change either. Content (`preview`) is attached per sink at send time, so a sink
   with previews off gets exactly `{title, deep_link}`. The built-in log sink never gets a
   preview. Previews are one line, scrubbed, URLs defanged, at most 280 characters.
4. **Titles are a closed set** keyed by notification kind (`model.TITLES`). Callers pass
   a kind, never a title.
5. **Deep links** must be on the server's own origin under `/`, `/i/`, `/c/` or `/panel/`,
   without query, fragment or credentials; anything else raises before any sink is called.
6. **Owner rules on events** target a connector sink as `sink:<instance id>` next to
   `log`. The event line goes as `preview`, so it needs previews on at the sink (and, for
   sensitive events, on the source instance as before); otherwise the sink gets the title
   "New activity" and a link to the activity page. A rule delivery never raises into the
   event collector.
7. **Untrusted answers.** Only `{"ok": true}` or `{"status": "ok"}` counts as delivered;
   sink errors are reduced to a fixed phrase, 10 s timeout, failures isolated per sink,
   20 messages per minute per sink.
8. **The Telegram bot belongs to the Telegram connector, not to the server package**
   (review fix; ADR 0003). The first cut shipped `notify/botsink.py` and `fakebot.py` in
   `selfmcp_server`; they duplicated `connectors/telegram` (`botapi.py`, `fake_botapi.py`,
   `setup_flow.py`, `deny.py`) under a different secret output name and were removed.
   WS-TG owns the one-time-code binding, the Bot API client and its fake, the `__notify`
   tool and the bot-chat denial. One contract:
   - secret output for the binding: **`bot_owner`** (the owner's user id; where the bot
     writes to). There is no `bot_owner_id` output.
   - `deny_values` for the bot chat is the **bot's** id (the number before `:` in the
     token, `deny.bot_id_of`), never the owner's id: seen from the user account the bot
     chat's peer is the bot, while the owner's id is the sender of every own message and
     the Saved Messages chat.
   - `__notify(title, deep_link[, preview])` answers `{"ok": true}` only after the Bot
     API accepted the message; anything else is a failure (decision 7).
   The server notify package keeps only the core side: service, model, sinks, CLI.
9. **No bot framework in M2b.** The connector needs `getMe`, `getUpdates` and
   `sendMessage` only and uses a small client that keeps the token out of every error.
   Amends ARCH §4.15/§7.3 ("aiogram 3.x"): reconsidered with the live connector (M4, B5).
10. **No callback buttons.** A notification carries one URL button to a core page; no
    callback can approve anything (ARCH §7.1).
11. **Re-enabling keeps previews.** `enable(previews=None)` applies the trust default only
    on the first enable; on a sink that is already enabled it keeps the owner's setting.
12. **Preview text loses invisible characters.** Besides controls, `clean_preview` removes
    Unicode `Cf` (bidi overrides and isolates, zero-width characters) and line/paragraph
    separators, before URLs are defanged, so text cannot be reordered on screen or hide a
    link from defanging.
13. **Callers that must not fail.** `notify()` raises `BadDeepLink` for a link that is not
    an own page. `emit` and the helpers built on it (`draft_*`, `vault_locked`,
    `connector_error`) send nothing in that case and return one failed `log` row.
14. **Rule targets are validated when written.** `RuleSinks` membership is a synchronous
    shape check. `NotifyService.rule_sink(instance_id)` refuses an unknown or removed
    instance and one without `provides: notify`; the CLI `rule-add --sink` path must call
    it before `NotificationRules.add`.
15. **Local mode links.** With a base URL that is not public https (PLAN M5, loopback),
    a sink still receives the title and link, but the link opens only on the server's
    machine and Telegram refuses it as a button. Core reports this as a `note` on
    `notify-enable` and `notify-test`; the Telegram connector falls back to the link as
    text. Sinks stay usable for "something is waiting".

## Recommended for WS-TG (from the removed bot sink, not applied here)
Send with `protect_content`; keep only a hash of the pending code; count wrong codes per
sender instead of voiding the code for everyone (a stranger must not be able to block the
owner's binding; 40 bits of entropy plus the 10 minute lifetime carry the security);
strip `Cf` characters from `title`/`preview` as core does.

## Why
Per-sink decisions at send time make acceptance #24 a property of one function instead
of every caller. One bot implementation in the connector keeps service logic out of
core (ADR 0003) and leaves a single contract to test offline.

## Not done here (shared changes for the integrator)
1. `build_module` wiring: `notify.attach(module)` exposed as `ConnectorModule.notify`;
   `notify_owner` → `connector_error`.
2. CLI: `add_notify_commands` registered in `connectors/cli.py`; `rule-add --sink <id>`
   resolving the name through `NotifyService.rule_sink`.
3. Outbox → `draft_created` (the outbox itself is M3).
4. Telegram connector: nothing to vendor. Its manifest keeps the `bot_owner` secret
   output and the bot id in `deny_values` (decision 8). Do not add the owner id there.
5. ARCH §4.15/§7.3 wording for decision 9; Inbox and Web Push (M3).

Acceptance status: #24 and #22 are proven at unit level and on the Postgres store with
fakes (`packages/server/tests/connectors -m m2b -k notify`). The `tests/integration -m
m2b` scenario (enabled sink, previews off, receives exactly `{title, deep_link}` on the
real stack) needs changes 1-2 and is the integrator's; until then WS-Notify is "built,
not integrated".

Integration: changes 1, 2 and the draft hook landed in [ADR 0039](0039-m2b-integration.md); the #24 scenario runs in `tests/integration/connectors`.
