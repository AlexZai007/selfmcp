# 0031 — M2a final review: findings 2–9 and WS-C5 front wiring

Date: 2026-12-03. Status: accepted (local). Follows ADR 0030. Finding 1 (F7, hub ↔ runner
path) is handled separately and not covered here.

## Context
The M2a final review left eight minor/major findings outside the F7 wiring, and ADR 0030
left the WS-C5 front wiring open (local-only refusal, `search_tools` device fields, per-hit
`applies` on notes). Each item below got a fix and a test.

## Decisions
1. **Look-alike wording (#2).** `connectors/policy.check_setup_text` (also used for instance
   titles by `registry._safe_title`) matches the block list and the server's host names on a
   confusable skeleton after UTS #39: a table of Cyrillic, Greek, Armenian, Cherokee, Lisu and
   IPA letters mapped to the Latin letter they imitate (every case form), marks dropped,
   `i/l/1/|` and `o/0` collapsed, `rn`→`m`, `vv`→`w`; NFKC already folds fullwidth and
   mathematical letters. A word that mixes Latin with letters of those scripts is refused
   outright (UTS #39 mixed-script). The table is curated, not the full Unicode
   `confusables.txt` (no new dependency); collapsing more than UTS #39 only makes a
   match-only check stricter. Test: `tests/connectors/test_m2a_review_fixes.py`.
2. **Consent for a client verified by its redirect (#3).** `ClientInfo.verified_by` is
   `cimd` | `redirect` | None. A DCR client whose redirect URIs are all claude.ai callbacks
   stays verified (codes only reach claude.ai) and keeps the official preset, but the
   heading, page title and picker show `claude.ai (verified by its return address,
   self-registered)`; the name it registered is always labelled "chosen by the app, not
   verified" unless verified by a CIMD host.
3. **Notes commit subject (#4)** names `principal.verified_family` or `unverified`, never a
   self-chosen family. The author line already followed F10.
4. **One deny list (#5).** `selfmcp_core.netdeny` (standard library only; imports nothing
   else from core) holds the ranges and three checks: `address_denied` (egress proxy,
   CIMD), `network_denied` (orchestrator CIDR rules) and `host_problem` (#6). 6to4, Teredo
   and local-use NAT64 are always denied; IPv4-mapped and well-known NAT64 are judged by the
   embedded IPv4, so DNS64 hosts still reach public addresses. The orchestrator and egress
   proxy now depend on `selfmcp-core`; their images install it with `--no-deps` (only this
   module is imported; tests check both the module's and the proxy's imports). The
   egress-proxy Dockerfile copies `packages/core`; the orchestrator image (F7) must do the
   same.
5. **Host rules (#6).** `{config.x}` values in `network.hosts` are checked when
   `selfmcp_orchestrator.mapping.run_spec` fills them, and static manifest hosts at parse:
   no `localhost`, single-label names, local suffixes, integer/shorthand IPv4 or whole-TLD
   wildcards. The orchestrator API and the proxy policy refuse numeric forms and TLD
   wildcards too but still accept Docker service names (test registries; the proxy refuses
   the private addresses they resolve to).
6. **`connect` on a DSN (#7).** Inference detects database/broker URLs (`postgres://`,
   `mongodb+srv://`, `jdbc:…`, …) and libpq keyword strings as `detected_as:
   connection_string` (outcome `unsupported`, nothing kept); the front replies "the address
   of a database or service (a connection string), not a connector" instead of the
   device-capability text.
7. **M1 `permissions.yaml` (#8).** The file carries `version: 2`. A file without it is
   migrated once on load: labels and `other` are dropped (emptied lists become `none`, so a
   migration only narrows access), the original is kept as `permissions.yaml.m1` (never
   overwritten), the new header lists every dropped subject. An invalid versioned file still
   fails closed. Comments of the old file live on only in the backup.
8. **Curated trust (#9).** `SourceOrigin.manifest_hash` is a contract field. The registry
   overwrites it with the hash of the manifest being installed (same serialisation as
   `selfmcp_core.connectors.manifest_hash`), so a caller cannot supply it. Vendor-extension
   keys (`x-…`, `_…`) whose words or word pairs are trust words are trust claims at parse
   and in the registry; the `claim-x-extension` xfail is gone.
9. **WS-C5 front wiring.** `search_tools` adds matching local-only capabilities
   (`local_mcps` facts of the owner's devices) as items with `local_only`, `available_on`
   and `callable_here`. A direct or `call_tool` call to such a name (`browser-control`,
   `browser_control__x`, `browser-control.x`) is refused with `not_on_this_device`
   ("available only on <device>") or, on its own device, `local_only` ("use it in this
   client"); never dispatched, never "unknown tool". `notes_search`/`notes_read` add
   `applies` (`true`/`false`/`null`) and `missing` for notes whose front matter has
   `applies_to`/`requires`, resolved against the call's device and the owner's device names;
   non-applying hits rank last, nothing is hidden. Front matter is read from the file per
   hit (≤ 8 KB); the index does not store it yet.

## Results (dev Mac, 2026-12-03)
- `pytest packages connectors tests/static` with Postgres: 1755 passed, 2 skipped,
  1 failed — `installer/tests/provision/test_bundle.py::test_every_service_has_a_memory_limit_within_budget`
  (1130 > 1100 MB), caused by the concurrent F7 change to `deploy/compose.yaml`, not by
  this change.
- `ruff check .` clean; `mypy packages` clean (228 files).
- `docker build -f deploy/images/egress-proxy.Dockerfile` builds; the image imports the
  shared deny list (6to4 of the metadata address refused).

## Why
Each fix closes the review's failure scenario at the layer that owns it, with one source of
truth where three copies had drifted (deny list) and narrowing-only behaviour where data from
an older version is upgraded (permissions).
