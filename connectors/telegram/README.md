# telegram connector

Purpose: first-party Telegram (ARCH §4.15, ADR 0038), one instance = one user account, service
mode, 160 MB. Imports only the SDK, `mcp` and `telethon` (only in `telethon_adapter.py`).
**Cloud installs only:** CIDR-only egress needs the host firewall; Local mode refuses it (#11).

Interface:
- Config: `api_id` (owner's own), `cache_chats` (ids or @usernames kept as plain text in the
  volume for local search; a removed chat is deleted at the next start), `cache_backfill`,
  `events_from` (`private` | `groups` | `all`).
- Slots `api_hash` (required), `bot_token` (optional); outputs `session`, `bot_owner`.
- `__setup`: phone → login code → optional cloud password → optional bot binding → `done`
  with `secret_outputs.session` (never stored or logged here). Flood waits → `retry_after_s`.
- Tools (`telegram__*`): `chats`, `history`, `search`, `get_media` (read, ≤ 10 MB); `send`,
  `reply`, `forward` (effect `send`: owner-approved drafts; local cap 20 sends/min).
- Events: `message.received` (preview ≤ 280 chars, sensitive), 10/s. Update counters
  (`tg-state.json`) are saved only when nothing waits to be sent: a crash or a stop repeats
  events, never loses them (over 1000 waiting → newest dropped, counted in `__health`).
  `instance.lock` refuses a second copy, for setup too.
- Notification bot (`provides: notify`): the owner sends `/start <code>` (one-time, 10 min,
  private chat); bare `/start` is ignored. `__notify(title, deep_link[, preview])` sends plain
  text + an `https` link button. `__health` shows `bot: failing` when the bot does not answer.
- `deny_values` (`deny.py`): the bot's chat and messages are refused in every tool argument
  and removed from every result, event and cache row.
- Egress: Telegram's published IPv4 ranges only (`net.py` = manifest `network.hosts`), no DNS;
  Bot API at a pinned address, certificate checked. `__health`: `egress: stale` if outdated.

Test (fakes only, no real account): `make telegram-test` (unit + hub scenarios),
`make telegram-test-own` (with Telethon), `make telegram-runner-test` (packed, in a real
runner, Docker), `make telegram-typecheck`. Pack: `make telegram-pack` (ADR 0038 #12).
