# installer/wizard (WS-Wizard)

Purpose: the local web wizard of ARCH §13.2 and its phases 2 "wizard", 5 "owner",
13 "recovery_kit" (ADR 0063).

Interface:
- `WebWizard`: the real `WizardBridge` + `DownloadSink`. `127.0.0.1` only, `Host`/`Origin`
  checks, one-time `/<token>` link swapped for an HttpOnly SameSite=Strict cookie, CSRF on
  every POST, CSP without script, `no-store`; `mint_url()`, `finish()`. Serves from its own
  thread (a busy install loop never freezes it); stepper (`stages.py`), live meter, Retry /
  Skip, problems on the last screen (ADR 0109).
- `render.py`: forms to HTML in the panel style (ADR 0099), no script: `Form.layout="rows"`
  = one row and a segmented control per choice; `FormField.show_when` hides a field via
  CSS `:has()` until that choice is picked; `render_done` = the last screen.
- `views.py` (ADR 0110): `FormField.view` / `group` (tree, status, bars, preview, pick,
  file; folded "Show details") and the last screen (`Finale`: link, numbers, prompts).
- `OwnerPhase`: password (simple/advanced) + vault, recovery phrase shown once and 3 words
  re-typed, passkeys (links to the server's origin; Local: its `localhost` alias), TOTP,
  statistics disclosure (`statistics.py`, default on), backup target or the "no backups"
  tick. Resumes from `OwnerSetupApi.status()`; checkpoints after each sub-step.
- `OwnerSetupApi` / `HttpOwnerSetup`: the server's `/setup/api/*` (wire format in
  `owner_api.py`), bearer = in-memory one-time setup token (`FlowContext.setup_token`).
- `RecoveryKitPhase` / `build_kit_pdf`: fpdf2 PDF in memory (server, phrase, restic
  password, TOTP recovery codes, SSH key); after a restart it re-fetches them with the
  owner's password or says what is missing; DONE only after "I saved it".
- `wizard_phases(ctx)`: the three phases for the daemon; `ctx.extra["owner_api"]`
  overrides the HTTP client (tests, e2e driver).

Secrets: only in memory (`SecretStr`, `KitMemory`); never in the state, the log or a page
that failed validation.

Test: `uv run pytest packages/installer/tests/wizard -q` (fakes in `wizard_fakes.py`).
