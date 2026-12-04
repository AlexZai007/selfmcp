# installer/contracts

Purpose: the seams of the M5 installer workstreams (PLAN M5 "Interfaces", ADR 0061).
Only the M5 foundation edits these files; workstreams import them.

Interface:
- `state.InstallState` — versioned pydantic state (local + server copy, `load_state`,
  `dump_state`, `merge_server_copy`); refuses secret-shaped strings.
- `phase.Phase` — `check(state) -> bool`, `async run(state, ui) -> state`; `step`,
  `run_phases`, `NeedsUser`, `PhaseFailed`, `status_line` (`DONE` / `NEEDS_USER: …`).
- `ui.WizardBridge` — `ask(Form) -> Answers`, `progress(line)`, `needs_user(msg)`;
  forms are data, `validate_answers` is the server-side check.
- `findings.Finding(kind, source_path, os, payload, sensitivity)`; `infer_entry` runs
  `selfmcp_core.connectors.infer` on the owner channel.
- `redaction.Redaction(path, offset, original, vault_ref)`, `Detection`, `RedactionMap`,
  `apply`/`restore`, `precision_recall`.

Fakes: `selfmcp_installer.testing` (`FakeWizard`, `ScriptedPhase`, fixture homes).

Test: `uv run pytest packages/installer/tests/contracts -q`.
