# claims-first-party fixture

Purpose: a manifest may never claim trust (ADR 0020 #2; ARCH §4.4a).

Interface: `selfmcp.connector.yaml` claims `trust: first_party`; `variants/` claim it as
a boolean flag, inside `publisher`, inside `source`, and as an `x-` extension. All must
be rejected at parse. `variants/no-claim.yaml` parses and must install from a git or
pasted source as `community`: every tool `send`, no badge, hints and tags only
proposals. The server is harmless (fixed strings).

Test: `uv run pytest connectors/tests/test_manifests.py -q` (WS-C1 owns the trust tests).
