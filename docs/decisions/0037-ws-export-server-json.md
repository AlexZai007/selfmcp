# 0037 — WS-Export: server.json export

Date: 2026-12-03. Status: accepted (done locally). Implements PLAN M2b WS-Export; ADR 0017 #2,
ADR 0025 #6/#9. Touches ARCH §4.3.

## Context
M2a shipped the `server.json` import only. M2b needs the reverse, so an author can publish
their own connector to the MCP Registry, and the acceptance "export → import round trip
lossless for every vendored sample". A manifest holds more than `server.json` can say, and
an exported file is public, so it must never carry a secret.

## Decisions
1. **`to_server_json(manifest, namespace=, org=) -> ServerJsonExport`** in
   `selfmcp_core.connectors.serverjson` (pure, offline). Status `ok | unsupported | rejected`,
   like the import. It never raises for a manifest it cannot export.
2. **Reverse mapping.** Templates go back to inputs: a whole `{config.x}`/`{secret.x}`
   becomes an input (`valueHint`, `isSecret`, `default`, `choices`, `format`), a mixed string
   becomes `value` + `variables`. Env and header slots are listed by their env/header name;
   when the slot name is not derived from that name (or a header has a prefix) the
   `variables` form keeps the slot name, because `auth.token_slot` refers to it. `oci`:
   tag and digest go into `identifier`, named volumes into `-v` runtime arguments. The chosen
   package or remote is written first and `provenance.alternates` after it, so the import
   picks the same one. `repository`, `websiteUrl`, `icons`, `$schema` and other publishers'
   keys under the publisher-provided `_meta` key come back from `provenance`.
   **Registry-owned `_meta` keys are not exported** (ARCH F17: a publisher writes under
   `io.modelcontextprotocol.registry/publisher-provided` only; the `official` block is the
   registry's). That is an expected difference: a warning, not a `lost` entry.
3. **`_meta` holds only what differs from an import's defaults**, under
   `io.github.<org>.selfmcp/connector` (org from an `io.github.<org>/...` name, else `--org`).
   The field list is unchanged (ADR 0025 #6): no trust, no new keys.
4. **Lossless is checked, not assumed.** Every export is imported back with all `_meta`
   proposals accepted and compared with the manifest; `ServerJsonExport.lost` names the
   fields that differ. Fields with no `server.json` home (`publisher`, `instances`,
   `account_kind`, `help_hosts`, `supersedes`, `requires_core`, `source.lock`,
   `entrypoint.command`, file and output slots, an id that is not the slug of the registry
   name) are reported there, never silently dropped. `export --strict` fails on any loss.
5. **No secret is published.** The export is rejected, and the reason names the place
   (a manifest path or a `server.json` pointer), never the value, when:
   a. a literal looks like a secret **by value**: argument, env or header value, config
      default, enum choice, placeholder, slot prefix. The value scanner matches whole values
      only, so a text is judged whole, then word by word, then by the pieces of each word
      (split on `: = , ; & @ / ?`), and `NAME=value` words by their name;
   b. a fixed value sits under a secret-sounding **name** (env or header name, the flag
      before it, a config default exported under such a name). A password a person chose
      looks like any other word, so the name is the only sign. Values that cannot be a
      credential (`true`, `false`, `0`, `1`, `yes`, `no`, `on`, `off`, `none`) pass; a
      number does not (it can be a PIN). The fix is a secret slot or a config property
      without a default;
   c. a URL carries a credential (userinfo, secret query value, path segment, fragment);
   d. a final pass over the **whole document** finds any of the above. It covers what is
      copied from `provenance` (alternates, other publishers' `_meta`, `repository`,
      `websiteUrl`, `icons`, `$schema`), descriptions and the SelfMCP `_meta` fields: an
      imported manifest was scrubbed, a hand-written, catalog or scaffolded one was not.
   `<removed>` (left by an import where it dropped a secret from an alternate) is not a
   secret: it stays a warning, because rejecting it would fail the round trip of an
   imported document that had a planted value. The file needs an edit before publishing.
6. **`git` and `local` sources are `unsupported`**: `server.json` has no package type for
   them. The connector is published to npm, PyPI or an OCI registry first.
7. **CLI**: `selfmcp connector export <id> --server-json [--namespace] [--org] [--out]
   [--strict]`. It reads the approved manifest only (core's `_review`/`_hold` notes are
   stripped; instance config and secrets are not involved). The document goes to stdout,
   losses and warnings to stderr.
8. **Three import fixes the round trip needed** (same file, behaviour of M2a import changes):
   a. a secret slot of a **remote** is no longer flagged `visible_in_process_list` (a remote
      has no process; URL-credential slots and `variables` slots now have one shape);
   b. a package transport URL with a **templated port** (`http://localhost:{port}/mcp`) is no
      longer read as an unparseable secret: before, the draft got a required orphan slot
      `url` that the owner was asked to fill. The same holds for a `{name}` port that no
      argument or variable defines: the URL is kept as written, with a note. On export a
      transport URL whose config property has no argument, env or header to carry it is
      `unsupported` (the format has no place to declare it);
   c. `_meta` proposals are validated **together** in order (`run` first), so `events`
      (valid only with `run.mode: service`) is not dropped from an exported service connector.
      Accepting `events` without `run` still fails in `apply_meta_proposals`.

## Why
The registry format is the lingua franca; SelfMCP-only data rides in the one place the
registry allows. Checking the round trip inside the exporter makes "lossless" a property of
each export the user can see, not only of the test samples.

## Results (local)
`uv run pytest -q packages/core/tests/connectors` 407 passed;
`uv run pytest -q packages/server/tests/connectors/test_export_cli.py` 3 passed; all 12
importable vendored samples round-trip to an equal manifest (same hash; registry-owned
`_meta` keys aside), as drafts and with proposals accepted. `ruff` and `mypy` clean for `packages/core` and `packages/server`.

## Open
Carrying `instances`, `account_kind`, `help_hosts`, `supersedes`, `requires_core` and
`publisher` in `_meta` needs a decision on the closed field list (ADR 0025 #6); until then
they are reported as lost.
