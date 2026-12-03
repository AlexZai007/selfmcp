# Connector fixtures

Test-only connectors (PLAN M2a WS-C4). Never shipped, never catalogued. Each folder is a
complete connector (manifest, lock, own README) installable as a `local` source, except
`postinstall-pkg` (npm). Core workstreams use them: WS-C2 (runners, egress, bridge),
WS-C3 (setup, events, trust), WS-C5 (identity). All values are synthetic
(`example.*`/`.test` names, documentation addresses).

Test: `uv run pytest connectors -q`.
