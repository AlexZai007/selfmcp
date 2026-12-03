# Connector fixtures (WS-C1)

Synthetic data for `packages/core/tests/connectors`; no real hosts, accounts or secrets
(`example.com` names, documentation IP ranges, values marked `PLANTED`).

- `serverjson/` — vendored `server.json` samples (2025-12-11 schema): npm, pypi, oci, nuget,
  cargo, mcpb, remote (streamable-http, sse), `_meta` extras, a `_meta` trust claim, and
  `planted-*.json`: literal secrets in env values, unused alternates, a remote URL and
  docker runtime arguments (none may reach the draft). The import test requires every input leaf to be consumed.
- `manifests/` — `selfmcp.connector.yaml` samples: a full service manifest, a remote one, and
  trust claims (`claims-*.yaml`, rejected at parse) with `no-claim.yaml` as the clean twin.

Test: `uv run pytest -q packages/core/tests/connectors`.
