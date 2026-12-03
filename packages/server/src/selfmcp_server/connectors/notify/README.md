# connectors/notify (WS-Notify, M2b)

Purpose: deliver core notifications to opt-in sinks (ARCH §7.3; ADR 0020 #22, #24, #25;
ADR 0035). Core writes every title; content reaches a sink only with previews on.

Interface:
- `attach(module, caller=None) -> NotifyService`: builds the service for a
  `ConnectorModule`; owner rules on events may then name `sink:<instance id>`.
- `NotifyService`: `options()`, `enable(id, accept_warning=, previews=None)`,
  `set_previews`, `disable`, `test`; `notify(Notification)` and the helpers
  `draft_created(draft_id, preview=)`, `draft_expiring`, `draft_expired`, `vault_locked`,
  `connector_error(id)`, `inbox_question()`; returns `Delivery` rows, never raises for a
  failing sink.
  A sink must be enabled, in a serving state and still declare `provides: notify`.
  Previews default on only for `first_party`; re-enabling keeps the owner's choice.
  20 messages/min per sink. `rule_sink(id)` validates a rule target and returns its name.
- `model.py`: kinds, `TITLES`, `check_deep_link` (own origin, `/i/`, `/c/`, `/panel/`,
  no query), `clean_preview` (one line, no bidi/invisible characters, URLs defanged,
  280 chars).
- `sinks.py`: `LogSink` (never logs previews), `ConnectorSink` (calls reserved
  `__notify(title, deep_link[, preview])`; only `{"ok": true}` counts), `RuleSinks`.
- A messenger bot (binding, bot API client, `__notify`, bot-chat denial) lives in its
  connector, never here (ADR 0035 decision 8).
- Wired by `build_module` as `ConnectorModule.notify`; the gateway calls `draft_created`
  for every new draft; `rule-add --sink <id>` targets a sink (ADR 0039).
- `cli.py`: `add_notify_commands(app, run, out)` -> `notify-list|enable|disable|test`.

Test:
- `uv run pytest -q packages/server/tests/connectors -m m2b -k notify`
