# 0058 — WS-Catalog review fixes: scan coverage, outcome-bound bulk approval, release gate, strict digests

Date: 2026-12-04. Status: accepted (done locally, not integrated). Amends ADR 0052 (#1, #2,
#4, #5, #7) after the independent critique of WS-Catalog. Touches ARCH §4.4, §4.10, §20.

## Context
The critic found three majors and seven minors. Each one is either fixed below or
rejected with a reason.

## Decisions
1. **The poisoning scan reads everything the model can see.** `pattern`, `$id`, `$ref`,
   `$anchor` and `$dynamicRef` values are scanned with the prose rules. They skip the
   mixed-script rule only, because a regex character class such as `[а-яa-z]` mixes
   scripts on purpose. Every string in `ToolDef.annotations` is scanned too (`title`
   included). A schema nested deeper than `MAX_SCHEMA_DEPTH` (now 32 JSON levels) is a
   finding (`too_deep`), so the tool is quarantined, not passed. Five corpus cases were added:
   annotation title, pattern, `$id`, and deep nesting.
2. **The bulk effects approval covers the outcome, not the decision text.** The target
   is `effects:bulk:<hash>`. The hash is over the sorted `(connector, tool, current, new)`
   tuples that actually change (`outcome_changes`). `preview` returns that target and the
   tuples (`BulkReviewResult.target`, `.changes`, defaulted fields). `apply` re-plans under
   the row locks and refuses with `ApprovalRequired` if the hash differs. That happens when
   a tool was added under the glob, or a proposal changed, after the preview. The confirm
   page shows the lowered and changed counts (`confirm.effects_bulk`) and one
   `connector / tool: from -> to` line per tool (first 30, then "and N more").
3. **`curated check --digests` implies `--strict`, and it writes nothing while any problem
   is left.** Release digests grant trust `curated`, so the image step fails on any lock
   that is unresolved or any entry that is unreviewed. Lock checks are tighter. The PyPI
   root pin must match `name==version` exactly (PEP 503 name, the token before whitespace
   or `;`). npm `link` entries are refused. Every npm package must have `resolved` on
   `https://registry.npmjs.org/`.
4. **Guarding fails closed.** `sync_upstream(kind=None)` is the default now. `None` takes
   the kind already recorded for the upstream. An unknown upstream is recorded as
   `remote`, which is guarded. Only an explicit `builtin` turns off the scan and pinning.
   The gateway registry passes `kind=provider.kind`. The `CatalogStore` protocol and the
   two test fakes accept `kind`. A test covers the gateway path on both stores.
5. **Hold flow.**
   - (a) Releasing a `quarantined` tool needs a passkey `ApprovalToken` for
     `connector.update` on `catalog:release:<exposed>:<def_hash[:16]>`. Without it,
     `ReleaseNeedsApproval` is raised and nothing changes. The panel confirm consumes the
     token. `changed` holds are released from the panel session alone, because nothing
     was flagged.
   - (b, c) Two new columns, `tool_catalog.hold_reason` and `held_previous`
     (`{description, def_hash}` accepted before a `changed` hold), are added in **migration
     0008** (`0008_m4_catalog_holds`, expand-only). It is a separate migration because
     0007 is already applied to local databases. If another workstream also adds an
     0008, the integrator chains them. `hold_detail()` returns both for the release
     screen.
   - (d) `on_hold` runs after the catalog lock is released.
   - (e) `rescan()` quarantines active rows of non-builtin upstreams that were synced
     before the scan existed. It is idempotent. The integrator runs it at startup.
6. **`other_tool` ignores siblings.** A name the syncing upstream reports itself is not a
   cross-tool reference. A second instance of the same connector is no longer held.
7. **The embedder reads the body capped.** It checks `Content-Length` first, then streams.
   It stops reading after `MAX_BODY` plus one chunk.
8. **`fetch` drops `--ignore-robots-txt`.** The upstream default, which follows robots.txt,
   stays in place. Nothing in the threat model needs to bypass it.

## Rejected / not done here
- "Install and run read-only under 160 MB" stays open in PLAN. It needs the real
  packages, which need the owner's OK to download. That work is paired with WS-Sources.
- `make ci-local`: the mypy and ruff errors the critic saw in other workstreams' files
  are gone in the current tree, and mypy and ruff are clean. The runner integration tests
  fail on this machine with `No space left on device` inside the Docker VM. That is an
  environment problem, not caused by this change. The integrator reruns them after
  freeing Docker disk space.

## Why
Each fix makes something fail closed that used to fail open: unread text, an approval
broader than what the owner saw, release digests without review, a forgotten `kind`.
The two exceptions are the sibling rule and the robots flag, which were plain mistakes.
