# 0039 — M2b integration: notify, relay and Telegram wired into the app

Date: 2026-12-03. Status: accepted. Integrates WS-Notify ([ADR 0035](0035-ws-notify-sinks.md)),
WS-Relay ([ADR 0036](0036-ws-relay-upstream-elicitation.md)), WS-Export
([ADR 0037](0037-ws-export-server-json.md)) and WS-TG
([ADR 0038](0038-ws-tg-telegram-connector.md)). Touches ARCH §1, §4.6, §4.9, §4.15, §7.3.

## Context
The four workstreams were built and reviewed in their own paths. Notify and the relay were
not reachable from a running server: nothing built the `NotifyService`, nothing told it
about drafts, no transport handed upstream questions to the relay, and their CLIs were not
registered. ADR numbers 0035–0038 did not collide, so nothing was renumbered.

## Decisions
1. **Notify is part of every `ConnectorModule`.** `build_module` attaches the service as
   `ConnectorModule.notify`; the M2a `notify_owner` closure keeps its log line and also
   calls `connector_error` (sinks learn only that an instance needs attention).
2. **The gateway reports new drafts.** `GatewayDispatcher` calls a `Deps.on_draft` hook
   after `create_draft`, as a background task: a slow or failing sink never delays or
   fails the model-facing "not sent yet" answer. The hook passes the draft id, a scrubbed
   one-line preview (tool name + arguments, `$secret` refs, never values) and the instance
   id; `NotifyService` decides per sink whether the preview is sent. `drain_notices()`
   waits for them at shutdown and in tests. Expiry notices stay with the real outbox (M3).
3. **CLI until the panel exists:** `selfmcp connector notify-list|notify-enable|
   notify-disable|notify-test`, `rule-add --sink <instance>` (validated through
   `NotifyService.rule_sink`), `selfmcp inbox list|show|answer|decline|relay`.
4. **One relay session per connector call, set by the instance provider.**
   `ConnectorInstanceProvider.call` opens `ElicitRelay.session(...)` (it is the instance
   view: id, title, derived trust), publishes it in the context variable
   `elicit_relay.current_session` for the duration of the transport call, and always ends
   it (`finish` on a result, `settle` on an error). The `ToolProvider.call` contract is
   unchanged. `RemoteUpstream` reads the variable and passes the session's callback to
   the SDK client, which is what makes it declare elicitation to that upstream.
5. **Not wired, on purpose, and listed in PLAN:**
   - *Questions from runner connectors.* The hub ↔ bridge link speaks 2025-06-18 with no
     client capabilities and does not read the bridge's server-message stream. Declaring
     elicitation there without reading that stream would turn today's immediate "client
     cannot be asked" error into a call that hangs until its timeout. It needs a stream
     reader in the bridge client first. First-party connectors do not ask questions.
   - *Relay to the AI client.* `relay_request`/`accept_relayed` (trust + owner toggle +
     signed `requestState`) are built and tested, but `mcp_front` does not return the
     `InputRequiredResult` or accept its retry: `ToolProvider.call` returns only a
     `ToolResult`, so this is a contract change, and real-client elicitation is unverified
     anyway (B2). Until then every question is Inbox-only, for every trust level, which is
     the stricter side of ADR 0020 #20.
   - *"New Inbox question" notification* (`ElicitRelay.on_new`): there is no notification
     kind for it; added with the panel Inbox (M3).
   - *WS-TG hardening suggested by ADR 0035* (per-sender wrong-code counting,
     `protect_content`, hash-only pending code): open, before live Telegram (M4).
6. **`make ci-local` covers M2b:** integration marker `m1 or m2a or m2b`, plus
   `tg-typecheck` (strict mypy on the connector) and `tg-own` (the connector's tests in its
   own locked environment, where the Telethon adapter test runs). Telethon is not added to
   the root environment: one dependency tree per connector stays the rule.
7. **Synthetic fixture values are built at run time** (`"0123456789abcdef" * 2`), so the
   secret scan needs no new allow-list entry.

## Results (dev Mac, Docker Desktop, 2026-12-03)
| Command | Result |
|---|---|
| `uv run pytest -q connectors/telegram packages/server/tests/connectors packages/server/tests/gateway -m m2b` | 184 passed, 1 skipped (Telethon is not in the root env; runs in `tg-own`) |
| `uv run pytest -q tests/integration -m m2b` (test DB + registries profile) | 13 passed: Telegram hub ×4, notify ×2 (#24, #22 → sink), packed connector in a real runner ×2, relay on Postgres ×4, relay through the hub ×1 |
| `make ci-local` | all run steps passed: lint, mypy (236 files), licences, static, stack-up, `db upgrade` + `db check`, unit-native 2019 passed / 3 skipped, unit-linux 2005 / 17 skipped, integration 42 passed / 1 skipped, tg-typecheck (14 files), tg-own 80 passed / 1 skipped; "Windows: not run (B1/B7)" |
| `make fakevps-e2e` | 15 passed in 4m49s (M1 smoke + the 7 M2a connector scenarios; no regression from the new call path) |
| gitleaks 8.24 (docker) over every changed and new file | no leaks (after decision 7) |
| personal-data grep over the same files | none: `example.*` names, documentation ranges, and Telegram's published ranges (the recorded exception, ADR 0038 #13) |

## Why
The provider is the one place that knows the instance, its trust and the caller, so the
session belongs there; a context variable keeps two transports and the provider contract
untouched. Reporting drafts from the dispatcher, not the outbox, keeps the outbox free of
connector knowledge until M3 replaces it. Leaving the two relay paths unwired is the safe
default: nothing is relayed that the policy would forbid, and no call can hang.
