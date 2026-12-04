# ops/export (WS-Export, M6)

Purpose: `selfmcp export` / `selfmcp import`, moving one server's data to a fresh install
of any mode (Local ↔ Cloud) (ARCH §14.3, §1.3; ADR 0074 #5, ADR 0075).

Interface:
- `selfmcp export --out FILE [--with-password] [--secrets-stdin]`, `selfmcp import FILE
  [--password] [--secrets-stdin]`. Phrase/password come from `SELFMCP_RECOVERY_PHRASE` /
  `SELFMCP_VAULT_PASSWORD`, stdin or a hidden prompt, never from arguments. Run as the
  database owner (`SELFMCP_EXPORT_DATABASE_URL`) with app, worker and vaultd stopped,
  `-f deploy/compose.ops.yaml` (memory for Argon2id). After import: `up`, then
  `selfmcp backup restore-keys` (vault unlock + server key, ADR 0078).
- `archive.py`: key slots (recovery HKDF, password Argon2id) and AES-256-GCM frames as
  streams `tarfile` reads and writes (`ArchiveWriter`, `ArchiveReader`).
- `dbcopy.py`: the `db` section, `COPY` text of the `export` tables in FK order; import
  writes the target's own rows of those tables aside (`import-aside/<stamp>/db/*.copy`).
- `service.py`: `export_archive`, `import_archive` (fresh check, staging, hash check,
  compatibility check before any file, "move aside, never delete", undo on failure,
  open drafts closed, `RESTORE_ORDER` up to `migrate`; the rest is the owner's).
- What moves: notes (git bundle, history), saved files, skills, profile, vault ciphertext,
  connector sources/volumes, outbox ledger, devices, the statistics choice; key files only
  VK-wrapped (plain only without a vault, ADR 0080). Never: tokens, sessions, OAuth
  clients, client connections.

Test: `uv run pytest packages/server/tests/ops -q` (DB tests need
`SELFMCP_TEST_DATABASE_URL`); `make e2e-export-import` (Local → Cloud fake VPS → Local).
