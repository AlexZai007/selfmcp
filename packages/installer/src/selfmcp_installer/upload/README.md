# upload/

Purpose: phases 8 "upload", 9 "verify" and 12 "connectors", and the installer's view of
the server (`InstallerApi`), wired by the integrator (ADR 0067).

Interface:
- `api.py` — `InstallerApi` = `device.hub.HubApi` + `ContentApi` (`put_file`,
  `put_document`, `manifest`, `backup_status`); `OwnerSessionSource`. Set on
  `FlowContext.api` / `.owner_session`; unset, `runtime` builds them (ADR 0071).
- `http.py` — `HttpInstallerApi` over the server's `/setup/api/*`: sign-in, one
  re-sign-in on `reauth`; `signin.py` — `WizardSignIn` (password + authenticator code).
- `content.py` — vault items + redaction map from the reviewed `FilterPlan`, then
  redacted uploads through the `RedactionBundle` gate; `upload-manifest.jsonl`.
- `runtime.py` — per-run cache shared by phases 6-12 (scan, migration plan, ledger,
  runner, server session) and the test seams in `ctx.extra`.
- `phase_set.py` — `UploadPhase` (content, then `migrate_and_register`; a reviewed file
  that changed re-runs the review once), `VerifyPhase` (`manifest_ok`,
  `restic_verified` for the cleanup gates), `ConnectorsPhase` (what runs, what needs the
  panel). `http.connect_entry` = `POST /setup/api/connect` (ADR 0103).

What never goes up: client configs, `client_env`, project `.mcp.json`, hard excludes,
placeholders, files the filter did not read or that changed since the review.

Test: `uv run pytest packages/installer/tests/flow -q` (both synthetic homes, every
phase through the daemon; `test_whole_install_server.py` against the real routes).
