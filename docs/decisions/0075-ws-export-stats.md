# 0075 — M6 export/import between modes and the statistics sender + relay

Date: 2026-12-04. Status: accepted (done locally). Implements PLAN M6 WS-Export and
WS-Stats on the contracts of ADR 0074 (#5, #6). Touches ARCH §12.2, §14.3, §2.
Reads ADR 0002 (Q4), 0041 #3, 0070, 0071, 0073, 0074.

## Context
Moving between Local and Cloud is `selfmcp export` → `selfmcp import` (ARCH §1.3, §14.3).
The archive format, the table policy and the restore order are fixed by ADR 0074; this
ADR records how they are run. Statistics are on by default but never before the wizard
choice; nobody hosts a relay or collector yet (ADR 0002 Q4, B8).

## Decisions
1. **Where and as whom.** `selfmcp_server.ops.export`, CLI `selfmcp export --out` /
   `selfmcp import`, run in a one-shot app container with app, worker and vaultd stopped
   (`docker compose run --no-deps`), as the **database owner** (`SELFMCP_EXPORT_DATABASE_
   URL`): the app role cannot read vaultd's tables (ADR 0070). Phrase and password come
   from environment variables, stdin or a hidden prompt, never from arguments. On export
   an initialised vault must open with the given phrase (and password, when a password
   slot is asked for), using vaultd's own wraps in `vault_meta`, so a mistyped phrase never
   seals an archive nobody can open.
2. **`db` section without `pg_dump`** (deviation from the contract's comment): the app
   image has no Postgres client, so `db/data.dump` is `COPY ... TO STDOUT` text of each
   `export` table in foreign-key order behind a small JSON index (columns, rows, bytes).
   Text `COPY` loads into any later expand-only schema. Rows filtered: `file` (saved
   only), `settings` (`SETTINGS_NOT_EXPORTED` and the derived `notes.index_marker`, so the
   new server re-indexes the notes it receives). An unclassified table stops the export.
3. **App key files travel** (new section `app_keys` = `secrets/keys/`, added to
   `contracts.bundle`): `server.key`, `outbox.key`, `files.key`, `calllog.key` seal or key
   rows that move (TOTP secret, outbox drafts, saved files, connector config, call-log
   hashes); without them the moved data is unreadable. They exist only inside the
   encrypted archive (same protection as the vault: 256-bit phrase or Argon2id password).
4. **Vault server key** (with ADR 0078). The `server_key` section is the file
   `secrets/server.key.wrapped` that the app keeps current while the vault is unlocked
   (`KeyWrapKeeper`, or `selfmcp backup wrap-keys` before stopping the stack): vaultd's
   `server.key` and the app keys sealed under VK. Import places it at the same path; after
   `up`, `selfmcp backup restore-keys` (password or phrase as JSON on stdin) unlocks the
   vault and installs the key, and only then is vaultd's service class ready (its
   healthcheck fails until then). Without a vault the section is an empty file
   (`server_key: absent` in the summary). The app keys travel in `app_keys` too, so a
   server without a vault still gets readable data.
5. **Import replaces, never deletes.** Fresh means: no owner, device, initialised vault,
   vault item, connector or outbox row. Steps run in `RESTORE_ORDER` (fetch, verify, stop,
   files, database, migrate); everything the target already had (notes repo, data-dir
   folders, key files, and its own rows of every table being loaded plus tables pointing
   at them) goes to `<data>/import-aside/<stamp>/` (rows as `db/<table>.copy`), because a
   fresh install already made built-in rows with other ids. Rows load in one transaction;
   sequences are moved past the loaded ids. Data loads straight into the target's head
   (≥ the archive's, `can_import`), so `migrate` has nothing left to do. The rest (vault
   unlock, server key, hostname, connectors, up, health) is printed as the next steps.
6. **Statistics sender** (`modules/telemetry`, registered by default): an hourly loop
   sends at most one payload per UTC day. Order: the send rule first (wizard choice from
   `<data>/setup/state.json`, `SELFMCP_TELEMETRY`, `SELFMCP_TELEMETRY_ENDPOINT`), so nothing
   is gathered before the choice; the exact bytes go to `stats_report` before sending; a
   retry sends the same bytes, five attempts a day. Inputs: live client connections by
   family (unknown family → `other`), tool-call statuses and auto-fixes of the last 24 h
   without eval runs, drafts expired, built-in modules, installed catalog ids (allow-list =
   the curated catalog, published in `docs/TELEMETRY.md`, a test keeps them equal).
   `zero_result_searches` stays 0 until search records it. Local mode's host OS comes
   from `SELFMCP_TELEMETRY_HOST_OS` (the container only knows Linux).
7. **Relay** (`packages/telemetry-relay`): Starlette, `POST /v1/stats` → schema check →
   forward body with `content-type` only → 204; 400/413/415/502 otherwise; uvicorn with no
   access log and no proxy headers. Collector retention (90 days raw, then daily
   aggregates) is written in `docs/TELEMETRY.md` for whoever hosts it (Q4).

8. **Memory for the one-shot.** Argon2id at the vault's cost (256 MiB) does not fit the
   app's 350 MB limit (OOM-killed on the 2 GB fake VPS). The stack is stopped during a move,
   so `deploy/compose.ops.yaml` (app `mem_limit: 768m`) is added with `-f` for the
   `docker compose run` of `export`/`import`.

## Shared changes made here
`contracts/bundle.py` (`app_keys` section), `server/cli.py` (registers export/import),
`server/app.py` (`modules.telemetry` in `DEFAULT_MODULES`), new `deploy/compose.ops.yaml`
(the provisioner and the Local bundle should ship it next to `compose.yaml`), `mk/export.mk`.

## Results (dev Mac, 2026-12-04)
| Command | Result |
|---|---|
| `uv run pytest packages/server/tests/ops/export packages/server/tests/telemetry packages/telemetry-relay` (test DB) | green: archive round trip and 6 tampering cases, wrong key, Local → Cloud → Local over real Postgres (devices move, tokens never, aside copies), wrong phrase refused, newer archive and unclassified table refused; send rule (nothing before the choice), once a day, same bytes on retry, payload snapshot = `docs/TELEMETRY.md`; relay in-process and as a real local HTTP server |
| `make e2e-export-import` | 1 passed (≈ 4 min): archive 16 KB, 29 rows; Cloud and Local B imports done through `migrate`, `restore-keys` with the password (Cloud) and the phrase (B) made vaultd ready |
| gitleaks v8.30.1 `dir` over every new path | no leaks |

Found on the way: Argon2id in the one-shot was OOM-killed at 350 MB (#8); a fresh Cloud
install already holds its own token rows (the test compares counts before and after).
Docker disk on the dev Mac ran out twice while other workstreams' beds were running; the
export bed is removed (its own volumes) after a run.

## Review fixes
See [ADR 0080](0080-ws-export-stats-review-fixes.md): key files only VK-wrapped when a vault
exists (#3 narrowed), manifest entries tied to their section, import undo, open drafts
closed, one statistics sender, the statistics choice travels, stale wrapped keys refused.
