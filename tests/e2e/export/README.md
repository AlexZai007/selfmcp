# tests/e2e/export

Purpose: `make e2e-export-import` (PLAN M6, ADR 0075): Local stack A → `selfmcp export`
→ a fresh fake VPS provisioned by the installer (Cloud + vaultd) → `selfmcp import` →
export again → a fresh Local stack B → `selfmcp import`.

Interface: `harness_export.py` (Local stacks via `LocalStack`, the bed via
`tests/fake_vps/harness.py` under its own project `selfmcp-e2eexport` and ports
2262/8128/8483/15030, file transfer through `build/e2e-export/xfer`); secrets made at run
time and passed only as environment variables. Local volumes are kept; the bed is
recreated at the start of a run and removed after it (its own volumes).

Proves: owner, device, vault ciphertext (byte for byte), notes with history move both
ways; tokens, client connections, OAuth clients never; import opens with the password
and with the recovery phrase; the source's token does not work on the target.

Test: `make e2e-export-import` (Docker, ≥ 10 GB free).
