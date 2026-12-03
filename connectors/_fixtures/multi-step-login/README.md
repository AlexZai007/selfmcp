# multi-step-login fixture

Purpose: proves interactive setup (ARCH §4.6, PLAN C3): phone -> code -> password via
`__setup`, a flood wait (`retry_after_s`), and a fresh `session` secret output.

Interface: manifest `fx-login` (`auth: interactive`, required slot `api_secret`, output
slot `session`). Fixed values (no real account): phone `+1555…` (`+15550000000` = flood
wait 30 s), code `24680`, password `fixture-cloud-pass`. `whoami` needs
`FX_LOGIN_SESSION`; `rotate_session` sends `secret_update` through the bridge.
Config `leak_to_stderr: true` prints every raw answer to stderr so core's scrubber test
can prove planted values reach no log (ADR 0020 #18).

Test: `uv run pytest connectors/tests/test_fixtures.py -k login -q`.
