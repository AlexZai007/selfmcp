# installer/testing

Purpose: test helpers for the M5 installer (ADR 0061); never imported by production code.

Interface:
- `FakeWizard` — scripted `WizardBridge` (answers per form id, records progress lines and
  `needs_user` messages; answers pass `validate_answers`).
- `ScriptedPhase` — a `Phase` whose check/run outcome is data; `new_state()`.
- `materialize(os, dest) -> HomeFixture` — copies `tests/fixtures/home/<os>/`, fills
  templates, generates images (`images.py`, SPECIMEN only).
- `planted.py` — secret-shaped values built at runtime from a seeded RNG (valid Luhn,
  IBAN, SNILS, INN checksums; fictional issuers), `SECRET_KIND` per generator.

Test: `uv run pytest packages/installer/tests -q`.
