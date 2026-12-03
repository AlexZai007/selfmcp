# 0038 — WS-TG: the Telegram connector

Date: 2026-12-03. Status: accepted. Touches ARCH §4.8, §4.15, §7.3; PLAN M2b WS-TG.

## Context
M2b needs `connectors/telegram` built on the public connector interface only, proven
offline: no real account, no real Bot API (live check is M4, blocked on B5).

## Decisions
1. **One adapter protocol, two implementations.** `adapter.TelegramAdapter` is the only
   surface the connector uses. `telethon_adapter.py` (the only module importing Telethon)
   and `fake.py` (in-memory world with a `pts` counter) implement it; setup, tools, events,
   cache and denials are the same code for both. The fake ships in the package and is
   selected only by `--adapter fake --fake-data <file>`, which the manifest never passes,
   so integration stacks can run the real process without Telegram.
2. **Setup** = phone → code → optional cloud password → optional bot binding, one flow per
   `__setup` session, 30 min TTL, 5 tries per step, at most 3 flows. The login uses a
   separate short-lived adapter; `done` returns `secret_outputs.session` exactly once.
   A valid existing session skips the login (re-setup only binds the bot).
3. **Update state in the volume, auth key never.** `tg-state.json` holds `pts/qts/date/seq`,
   per-channel `pts` + channel access hash (useless without the auth key) and the account
   id. They are loaded into Telethon's message box, then `catch_up()`. Counters are written
   only when the event queue is empty and no event is being sent, never on a timer and
   never on stop with events still queued, so a crash or a stop repeats events instead of
   losing them. The one declared loss: more than 1000 events waiting (core refuses them
   for minutes) drops the newest and counts them in `__health.dropped`; the messages stay
   readable through `history`/`search`. Another account id drops the counters and the
   plain-text cache.
   This uses Telethon internals (`_message_box`, `_mb_entity_cache`), so Telethon is
   pinned by the lock and the round trip is tested offline; B5 verifies it live.
4. **No overlap, connector side.** Besides the orchestrator lock (ADR 0020 #8) the service
   holds `flock` on `instance.lock` in its volume; a second copy reports `error` in
   `__health` and never connects. `__setup` takes the same lock before every step, so a
   copy without it can neither probe the stored session nor start a new login.
5. **Bot API without a framework (deviation from §7.3 "aiogram").** Only `getMe`,
   `getUpdates` (while binding) and `sendMessage` are needed, there is no DNS in the runner
   and the memory limit is 128 MB, so `botapi.py` is standard library: it connects to a
   pinned address inside Telegram's ranges and verifies the certificate for
   `api.telegram.org`. Deep links are URL buttons, so there is no callback data and
   nothing to HMAC-sign. `__notify` accepts `https` links only, plus plain `http` to
   loopback (a Local-mode hub); if the Bot API refuses the button (loopback, bare hosts)
   the link is sent as text. Messages are plain text (no parse mode). `__health` probes
   `getMe` at most every 5 minutes and remembers the last failed notification, so a wrong
   token or an unreachable address shows as `bot: failing` + `bot_error`, not `bound`.
   The single pinned address is taken from public knowledge and is **not verified**
   (resolvers on the build machine answered with an address outside Telegram's ranges);
   confirming it, and adding a second one, is part of B5.
6. **Binding (ADR 0020 #25).** The connector issues an 8-character code (40 bits, 10 min),
   drops every update that existed before the code, and accepts only `/start <code>` from
   a human in a private chat. Bare `/start`, wrong, expired or rotated codes, groups and
   bots are ignored without any reply; 10 wrong codes rotate the code. The sender id is the
   `bot_owner` secret output (a second output slot next to `session`).
7. **`deny_values`.** The bot's user id is the number in front of its token, so the denial
   needs no network. The bot chat is refused in every chat argument (id, @username, link,
   forward source and target) and the bot's messages are removed from lists, history,
   search, media, cache and events, in any chat. Global search over-fetches so hidden rows
   cannot crowd out real ones.
8. **Egress = Telegram's published IPv4 CIDRs only** (`net.CIDRS` equals `network.hosts`,
   tested). `__health` says `egress: stale` when Telegram used an address outside the list.
   IPv6 ranges wait for IPv6 runner networks (ADR 0029).
9. **Config is scalar; one argv item per flag.** `cache_chats` is a comma-separated string,
   because `{config.x}` renders a list as its Python repr. Every templated argument is
   written `--flag={config.x}`: group and channel ids are negative, and a separate value
   such as `-1001,-1002` was read as an option, which ended the process before the MCP
   server started. A command line that still cannot be read no longer exits either: the
   connector serves `__health` (`error`) and `__setup` instead of restart-looping. A chat
   removed from `cache_chats` loses its stored text at the next start (skipped only when
   Telegram could not resolve the list right then). `events_from` (`private` default, `groups`, `all`)
   keeps busy groups and channels from hitting the per-instance event cap.
10. **Conservative limits (R7).** `flood_sleep_threshold=0` (flood waits surface as
    `retry_after_s` or an `isError` with the wait), 20 sends per minute locally, media
    ≤ 10 MB, plain text only.

11. **Local mode cannot run this connector (known limit).** The egress is CIDR-only
    (MTProto is raw TCP, there is no host name to give the egress proxy) and ADR 0029 #4
    refuses CIDR egress without `SELFMCP_ORCH_FIREWALL=host`, which Local mode and Docker
    Desktop do not have. "Connect Telegram" therefore works on a Cloud install only; in
    Local mode the start is refused with "CIDR egress needs firewall=host". This is the
    same fail-closed rule that keeps every runner connector out of Local mode today (PLAN
    status, M2a known limits); it is stated here because ARCH §1 still says Telegram is
    identical in Local mode. A Local path (MTProto through a SOCKS/CONNECT proxy that
    allows the published ranges) is an open PLAN item, to be decided before M5. A test
    asserts the refusal (`tests/integration/runners/test_telegram_runner.py`).
12. **Packing and memory, measured in a runner** (`selfmcp-runner-python:dev`, arm64).
    - Telethon needs `pyaes`, published only as a source archive. The connector names it
      in `[tool.selfmcp.pack] sdist`; `tools/pack_connector.py` builds exactly those names
      (from the archive whose hash the lock pins) and keeps `--only-binary :all:` for the
      rest. Nothing is built in the install container.
    - Runners never write bytecode, so Telethon's generated API modules were compiled in
      memory at every start: 203 MB RSS (230 MB peak) and 11 s at 0.25 CPU, which the
      128 MB limit killed before the first tool call. `[tool.selfmcp.pack] precompile =
      ["telethon"]` ships that one package as bytecode only (`x.pyc` in place of `x.py`,
      compiled by the runner image's Python at pack time): 92 MB RSS, 3 s. A runner image
      with another Python minor version needs a re-pack; it fails loudly (bad magic
      number), like the binary wheels beside it.
    - Whole runner (bridge included, `docker stats`): 60 MiB on the fake adapter, 86 MiB
      with the real adapter loaded and one failed login. The limit is **160 MB** (was 128):
      headroom for a connected client and a 10 MB download held as bytes + base64. With one
      mailbox (128 MB) that is 288 of the 300 MB service budget.
    - `connect()` is capped at 25 s: on a network that drops packets Telethon retried for
      over a minute and the setup page hung.
13. **Exception to "no IP addresses in the repo".** Telegram's published IPv4 ranges and one
    Bot API address inside them appear in `selfmcp.connector.yaml` and `net.py`. They are
    public service infrastructure, not personal data, and the egress allow-list cannot be
    written without them. `connectors/tests/test_manifests.py` allows an address only when
    it lies inside the CIDR egress entries of the same first-party connector's manifest
    (global, prefix ≥ /20) and only in that connector's folder; fixtures stay limited to
    documentation ranges.
14. **Tool namespace is `telegram__*`** (the default: the connector id), not `tg__*` as
    ARCH wrote; ARCH §2, §4.2, §4.15 now say `telegram__*`.
15. **Checked once, 2026-12-03:** every `supersedes` entry exists on PyPI, npm or GitHub;
    strict mypy is clean for `connectors/telegram/src` (`make telegram-typecheck`; Telethon
    has no type information, so its three import lines carry an ignore). Connectors are
    not in `make ci-local`'s mypy step; adding `telegram-typecheck` there is the
    integrator's call.

## Not done here (shared, for the integrator)
- Root `connectors` dependency group has no Telethon, so one adapter test is skipped in the
  root environment and runs in the connector's own (`make telegram-test-own`).
- ARCH §7.3 still says "aiogram" (#5) and §1 "Telegram identical in Local mode" (#11).
- The review screen shows the orchestrator's raw CIDR refusal in Local mode (#11); a plain
  sentence belongs to the lifecycle module (WS-C3), not to the connector.
- `make ci-local` runs integration with `-m "m1 or m2a"`; the M2b scenarios need `m2b` added.

## Test
- Unit: `uv run pytest -q connectors/telegram -m m2b`; with Telethon: `make telegram-test-own`.
- Hub scenarios (real connectors module, gateway dispatcher and outbox; the connector runs
  in-process on the fakes): `uv run pytest -q tests/integration/connectors -m m2b` — setup,
  `search`/`history`, send/reply/forward → draft (Telegram sees nothing until approval),
  `message.received` → instance-bound rule, bot chat denied, bare `/start` ignored,
  duplicate start refused.
- Real runner (Docker; packs the connector, starts it from its manifest, measures memory):
  `make telegram-runner-test`.
