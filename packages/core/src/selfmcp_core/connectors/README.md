# selfmcp_core.connectors

Manifest, trust, `server.json` import/export and offline inference (PLAN M2a WS-C1, M2b
WS-Export; ARCH §4.2-§4.4a, §4.14; ADR 0017, 0020, 0025, 0037). Pure Python, no network.

## Interface
- `parse_manifest(text | mapping) -> Manifest` (pydantic, frozen; satisfies
  `contracts.ConnectorManifest`). Raises `ManifestInvalid`; `code == "trust_claim"` when a
  manifest tries to declare trust. `manifest_hash`, `json_schema()`.
- `derive_trust(SourceOrigin, ReleaseDigests) -> Trust`; `explain_trust` adds the reason.
  `first_party` only for `/app/connectors/<id>` + matching release digest; `curated` only for
  `/app/catalog/connectors/<id>.yaml` + matching pin + matching manifest hash.
- `gate(manifest, trust, approved=...) -> GatedManifest`: effects/hints applied per trust
  (below `curated` they are proposals until the owner approves `<tool|glob>.<key>`).
- `from_server_json(doc) -> ServerJsonImport`. `_meta` `effects`/`tool_hints` enter the draft
  (gated); `run/volumes/network/events/auth/provides/placement` stay in `meta_proposals`
  until `apply_meta_proposals`. `to_server_json(manifest, namespace=, org=)` ->
  `document`, `lost` (fields an import would not get back), `warnings`; refuses anything
  secret-looking (by value or by name); `git`/`local` sources are `unsupported`.
- `infer(text, channel, catalog=InferCatalog(...)) -> InferResult`: closed launcher grammar,
  `docker run` allow-list (`parse_docker_run`), secrets by name and value. Model channel:
  values dropped. Owner channel: values only in `Inference.owner_values` (never in the
  draft, `public()` or `repr`); core vaults them before storing the draft.
- `placement.advise`: keep on this computer or move to the server, over `catalog/local-only`
  data (`load_local_only`); `infer(..., placement="server")` = owner's move (ADR 0085).
- `SupersedesIndex`: matches pasted packages against manifest `supersedes` data.
- `runconf`: per-copy run settings (args, env, vault env, `/config` files, data folder),
  `secret_values_in(text)`, `rewrite_files` (local config path -> `/config/<name>`,
  `Inference.files`) (ADR 0100).

Schema `docs/schemas/connector.v1.json` is generated (a test checks it):
`uv run python -m selfmcp_core.connectors > docs/schemas/connector.v1.json`.
Test: `uv run pytest -q packages/core/tests/connectors` (fixtures: `tests/fixtures/connectors/`).
