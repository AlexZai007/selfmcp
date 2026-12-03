# Curated catalog (`catalog/connectors`)

Purpose: the connectors SelfMCP ships as trust `curated` (PLAN M4, ARCH §4.4a, ADR 0052).
Trust comes only from this path inside the image + the release digests; no file here
declares it.

One entry = three files:
- `<id>.yaml` — the connector manifest (`selfmcp.connector/v1`), `source.lock: <id>.lock`.
- `<id>.lock` — `selfmcp.lock/v1`: exact package + version; once resolved, `files` holds the
  `package-lock.json` / `requirements.txt` (every package hash-pinned) the installer uses.
  The pin in the release digests is the sha256 of this file.
- `<id>.catalog.yaml` — the review record: tools with effect, EN/RU tags (4-8 words each),
  summary words, `server_json_lossless`, `reviewed_at`.

Rules (checked by the loader, so CI fails on a bad entry): the three files agree; record
effects equal the manifest's; every glob matches a listed tool; tags pass the word
template; our own text passes the poisoning scan; the `server.json` round trip matches the
record. Release builds use `--strict`: resolved locks and a `reviewed_at` date.

Current state: 10 entries, locks unresolved (needs the public registries: owner-run
`resolve`), tool lists not yet checked against the pinned artifacts (`reviewed_at` empty).

Check: `uv run python -m selfmcp_server.catalog.curated check [--strict] [--digests out.json]`.
Resolve (network, owner): `uv run python -m selfmcp_server.catalog.curated resolve [ids]`.
Test: `uv run pytest packages/server/tests/catalog/test_m4_curated.py -q`.
