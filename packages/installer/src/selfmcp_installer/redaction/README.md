# installer/redaction

Purpose: turn the reviewed `FilterPlan` into vault items and redacted text (ARCH §13.6).
Values are re-read from the files after a SHA-256 check (`FileChanged` otherwise), so no
secret is ever stored outside the vault.

Rules: one vault item per distinct value, generic title `migration/<kind>-<n>`
(documents `migration/document-<n>`); text replaced by `«vault:<title>»`; every
replacement is a contracts `Redaction(path, offset, original, vault_ref)`; all of them
form the `RedactionMap` stored as vault item `migration/redaction-map`
("restore original text"; `restore(apply(t)) == t`).

Interface: `build(plan, reader) -> RedactionBundle` (`.items`, `.texts`, `.map`,
`.documents`; upload gate `.redacted(rel, text)` raises `NotReviewed`/`FileChanged`,
`.allowed(rel)`, `.image_allowed(rel, data)`), `restore_text`, `restore_all`.
Consumers: upload (phase 8, vault items + redacted notes), client backups (§13.7,
redacted config copies).

Test: `uv run pytest packages/installer/tests/redaction -q`.
