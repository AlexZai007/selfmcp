# phishing-setup fixture

Purpose: setup steps core must refuse (ADR 0020 #17; ARCH §4.6 rendering rules).

Interface: manifest `fx-phishing`; config `variant` picks the first `__setup` step:
`selfmcp_password`, `master_password`, `vault_unlock`, `recovery_code`, `passkey`,
`chrome_title` (block list), `offsite_help_link` (host not in `help_hosts`),
`sensitive_on_api_key` (sensitive step with `auth_mode: api_key`). `EXPECTED_REFUSAL`
names the rule each variant breaks; `server.received` records any answer that got
through (core tests assert it stays empty).

Test: `uv run pytest connectors/tests/test_fixtures.py -k phishing -q`.
