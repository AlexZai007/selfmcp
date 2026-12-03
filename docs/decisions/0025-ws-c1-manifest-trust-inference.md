# 0025 — WS-C1: manifest, trust, server.json import, offline inference

Date: 2026-12-03. Status: accepted (done locally). Implements PLAN M2a WS-C1; ADR 0017 #1/#2/#9,
ADR 0020 #1/#2/#3/#12/#13/#14/#40. Touches ARCH §4.2, §4.3, §4.4a, §4.8, §4.14.

## Context
The server (WS-C3) and the installer both need one pure, offline implementation of the
manifest, trust derivation and "paste anything" inference that a hostile package or a
prompt-injected model cannot steer.

## Decisions
1. **Manifest** is a frozen pydantic model, `extra="forbid"` everywhere. Trust-looking keys
   (`trust`, `first_party`, `official`, `verified`, `badge`, ...) at the top level or in
   `publisher/source/run/network/entrypoint` are rejected with code `trust_claim`; any other
   unknown key is rejected too. Cross-field rules: templates reference declared config/secret
   names only; network hosts are public CIDRs, host names, one-label wildcards or exactly
   `{config.x}`; events only for `service`; `sse` only for remote; reserved `__*` names never
   get hints, effects, slots or event types; `config` is the elicitation subset (no
   `format: password`, help links only to `help_hosts`).
2. **Parser hardening.** Manifests over 256 KB and YAML aliases are refused (alias bombs).
   All URLs must be `https`. Remote MCP and OAuth server URLs (the app connects to them)
   must also not name `localhost`, local-only suffixes, single-label names or non-public IP
   literals (offline pre-check; the SSRF guard on resolved addresses stays where connections
   are made). Git and registry URLs are fenced by the install container's network rules
   (§4.8), so local test registries and bare repos stay usable.
3. **Documentation IP ranges** (RFC 5737, RFC 3849) are accepted in `network.hosts`. They
   are never routed, so they grant nothing, and fixtures need no real addresses.
4. **Trust** = `derive_trust(SourceOrigin, ReleaseDigests)`; the manifest is not an input.
   `first_party` needs the exact normalised path `/app/connectors/<id>` and a digest equal to
   the release list entry (constant-time compare); `curated` needs
   `catalog/connectors/<id>.yaml` and a matching pin (tightened in #13). A failed check falls back to `user` /
   `community`, never up.
5. **Hint gating** (`gate`): below `curated`, declared non-`send` effects, `long_running`,
   `timeout_s` (capped 15 min), tags (half weight) and `secret_args` are proposals the owner
   approves per tool or per effects glob; `cold_start_pin` is never enabled below `curated`
   (max 2 per instance otherwise); `sensitive_output` is always honoured (raise-only).
6. **server.json import only** (export moves to M4 with `selfmcp connector export`).
   Lossless = every input leaf is mapped or kept in `provenance` (`alternates`, other `_meta`
   keys, icons, repository). Named arguments with no value keys are bare flags. For `oci`,
   `runtimeArguments` are parsed with the `docker run` allow-list and become `env`/`volumes`,
   not templates. Literal secret values in a `server.json` are dropped (slot kept, note added).
   The SelfMCP `_meta` key may carry only the documented fields and never trust.
7. **Inference** outcomes: `draft | device_capability | superseded | unsupported | rejected`.
   Shell launchers are `rejected`; local programs and package launches with local path
   arguments are `device_capability`; `pnpm dlx`, `bunx`, `pipx run` are `unsupported` until M4.
   Secrets are detected by name and value (userinfo, Bearer, known prefixes, JWT, PEM,
   entropy >= 3.5 bits/char on 20+ chars) including keys embedded in URL path segments.
   Model channel: values dropped. Owner channel: values only in `owner_values`, which is
   excluded from `repr` and `public()`. Review probes are listed as text, never run here.

## Why
Every rule an attacker could aim at (trust, effects, egress, secrets, launchers) is decided by
data core observed, not by data the package or the model supplied, and the module has no
network imports at all (a test enforces it), so "zero outbound requests" holds by construction.

## Results (local)
`uv run pytest -q packages/core/tests/connectors`: 349 passed after the review fixes (256 before). `uv run ruff check packages/core`
ok; `uv run mypy packages/core` ok. Every `selfmcp.connector.yaml` in `connectors/` parses
(the `claims-first-party` fixture is rejected with `trust_claim`).

## Review fixes (independent critic, 2026-12-03)
8. **No secret reaches a draft, a note or a reason.** Any URL userinfo (user name too) is a
   secret slot `url_userinfo`; a secret-looking fragment is dropped; drafts never keep a
   fragment, and the manifest refuses one. Values are also secret when they are a header
   line (`Authorization: Bearer x`, the mcp-remote `--header` pattern), a keyword DSN with
   `password=`, or a URL that `split_url` would change. Arguments keep their shape (URL
   minus credentials, header name and scheme) with only the secret part templated.
   `server.json`: unchosen packages/remotes, provenance and kept `_meta` keys are scrubbed;
   remote and transport URLs go through `split_url`; `isSecret` docker runtime variables
   become env secret slots (a secret volume or positional is rejected); a
   `registryBaseUrl` with credentials is rejected. Reasons name options, never values, and
   pass through a redactor.
9. **`_meta` split.** `effects` and `tool_hints` go into the draft, because `gate` already
   makes them proposals below `curated`. `run`, `volumes`, `network`, `events`, `auth`,
   `provides` and `placement` widen the container, so they stay out of the draft as
   `meta_proposals` (`Inference.proposals`, confidence `inferred`) until the owner accepts
   them (`apply_meta_proposals`). A `server.json` is never `curated`.
10. **Hidden characters** = every `Cf` character, controls except `\n\t`, variation
    selectors and blank fillers, checked in every text a reviewer reads (tags, publisher,
    secret labels/descriptions/prefixes, `account_kind`, effects globs, hint keys).
11. **Shorthand IPv4 hosts** (`127.1`, `0177.0.0.1`, `0x7f.1`, a bare integer) are parsed the
    way `inet_aton` does, without any lookup, and refused when not public.
12. **Volume paths** use the orchestrator allow-list (`/var/lib/<x>` or `/data/<x>`, no `..`,
    `//` or odd characters; names `[a-z][a-z0-9_]{0,31}`), also for `docker run -v`. A bare
    `/data` is refused. **Connector ids** are `[a-z][a-z0-9-]{0,39}`, as in the registry.
13. **`curated`** needs the exact `/app/catalog/connectors/<id>.yaml`, the artifact pin and
    the manifest hash in the new `catalog_manifests` release table. Until `SourceOrigin`
    carries `manifest_hash`, no origin is `curated` (fail closed; the catalog ships in M4).
