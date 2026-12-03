# selfmcp_core.connectors

Manifest, trust, `server.json` import and offline inference (PLAN M2a WS-C1; ARCH §4.2-§4.4a,
§4.14; ADR 0017, 0020, 0025). Pure Python, no network, shared by the server and the installer.

## Interface
- `parse_manifest(text | mapping) -> Manifest` (pydantic, frozen; satisfies
  `contracts.ConnectorManifest`). Raises `ManifestInvalid`; `code == "trust_claim"` when a
  manifest tries to declare trust. `manifest_hash`, `json_schema()`.
- `derive_trust(SourceOrigin, ReleaseDigests) -> Trust`; `explain_trust` adds the reason.
  `first_party` only for `/app/connectors/<id>` + matching release digest; `curated` only for
  `/app/catalog/connectors/<id>.yaml` + matching pin + matching manifest hash.
- `gate(manifest, trust, approved=...) -> GatedManifest`: effects/hints applied per trust
  (below `curated` they are proposals until the owner approves `<tool|glob>.<key>`).
- `from_server_json(doc) -> ServerJsonImport` (import only; export is M4). `_meta` `effects`/
  `tool_hints` enter the draft (gated); `run/volumes/network/events/auth/provides/placement`
  stay in `meta_proposals` until `apply_meta_proposals` (owner accepted them).
- `infer(text, channel, catalog=InferCatalog(...)) -> InferResult`: closed launcher grammar,
  `docker run` allow-list (`parse_docker_run`), secrets by name and value. Model channel:
  values dropped. Owner channel: values only in `Inference.owner_values` (never in the
  draft, `public()` or `repr`); core vaults them before storing the draft.
- `SupersedesIndex`: matches pasted packages against manifest `supersedes` data.

## Schema
`docs/schemas/connector.v1.json` is generated:
`uv run python -m selfmcp_core.connectors > docs/schemas/connector.v1.json` (a test checks it).

## Test
`uv run pytest -q packages/core/tests/connectors` (fixtures: `tests/fixtures/connectors/`).
