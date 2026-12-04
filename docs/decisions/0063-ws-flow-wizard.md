# 0063 — WS-Flow + WS-Wizard: daemon, CLI, local wizard, owner setup, recovery kit, Local mode

Date: 2026-12-04. Status: accepted (done locally; not wired to a real server yet).
Implements PLAN M5 `installer/{daemon,cli}.py`, `installer/wizard/**` and "Local mode".
Touches ARCH §1.3, §5.4, §12.2, §13.1–13.3, §13.9. Reads ADR 0004, 0020, 0049, 0059, 0061.

## Context
ADR 0061 fixed the contracts (`InstallState`, `step`, `status_line`, `WizardBridge`).
This workstream runs them: the detached daemon, the commands the installing agent calls,
the local wizard, phase 5 (owner) and phase 13 (recovery kit), and Local mode.

## Decisions
1. **`Host` is the only OS seam** (`daemon.py`): `kind` (macos/windows/linux), the env
   map and a command runner are data, so the Windows behaviour (`USERPROFILE`, `icacls`
   owner-only ACLs, `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`, `pythonw.exe`,
   `rundll32` to open the browser, PowerShell `Set-Clipboard`, UTF-16 `wsl` output) is
   tested on macOS/Linux with a fake runner. Linux (CI only) reports as `macos`.
2. **`~/.selfmcp` is owner-only** (`chmod 700` / `icacls (OI)(CI)F`); files are written
   temp-then-`os.replace` and are private before the first byte. A folder that cannot be
   written is the sandbox signal → `NEEDS_USER` from `start` itself. A sync root
   (iCloud, OneDrive) gives a warning line in the log. Nothing is deleted: `start --new`
   renames the old state to `install-state.<ts>.json`; control requests are renamed.
3. **One status line per command.** `status` adds two cases the contract cannot see: no
   state (`FAILED: preflight: no install in progress; run: selfmcp-install start`) and a
   dead daemon (`FAILED: <phase>: the installer process stopped; run: selfmcp-install
   resume`; pid + process start time, so a reused pid is not "alive"). `status --wait N`
   returns at the first final line. Exit 0 for DONE/RUNNING/NEEDS_USER, 1 for FAILED,
   2 for `restore` (placeholder until M6).
4. **While the owner is needed, the saved state says so.** The daemon wraps the wizard:
   an open form or `needs_user` overlays `needs_user` with a plain instruction on the
   saved copy ("finish the step "<title>" in the SelfMCP installer window ..."), so the
   agent's `status --wait` loop stops and relays it; the overlay is removed on answer.
5. **Retry** after `NEEDS_USER`/`FAILED`: the wizard's button or `resume` (a running
   daemon gets `control/retry` + `control/reopen`, which mints a fresh one-time link and
   opens the browser). An idle daemon exits after 24 h; `resume` spawns a new one.
6. **The daemon saves after every step and pushes the server copy** through
   `FlowContext.server_state` (set by WS-Provision); on start it merges the server copy
   when the install ids match (O14). Phases skipped for the mode are marked `skipped`
   without needing a phase object (the contract's `run_phases` would mark a missing
   `ssh` phase `failed` in Local mode). A result the state refuses as secret-shaped is
   recorded as a plain `failed` instead of crashing the daemon; overlay messages are
   masked.
7. **Phase providers**: each workstream exposes `selfmcp_installer.<pkg>.phase_set.
   phases(ctx: FlowContext) -> [Phase]` for `PHASE_PROVIDERS` (`provision`, `scan`,
   `filter`, `migrate`, `clients`, `device`, `trash`); an absent module means its phases
   are missing (`FAILED: <phase>: phase not available`), a broken one raises.
   `FlowContext` carries the host, `~/.selfmcp`, the SSH password from `--password-stdin`
   (memory only, passed to the daemon through its stdin pipe), key path, bundle dir, app
   image, server-state store, setup-token source, `KitMemory`, the download sink and the
   wizard link minter.
8. **Wizard (S19)**: `127.0.0.1:<random>`, `Host` must be `127.0.0.1:<port>` or
   `localhost:<port>`, POSTs need the same `Origin` and the session's CSRF token; the
   one-time URL token is spent on first use (also when expired) and becomes an HttpOnly
   SameSite=Strict cookie; CSP `default-src 'none'` with a nonce for one style block and
   no script; meta refresh only on the progress page; a re-shown form never echoes a
   secret. The server stops after DONE (10 s grace for the last page).
9. **Owner setup talks to the server's setup API** (`/setup/api/*`, bearer one-time
   setup token, JSON; wire format in `wizard/owner_api.py`). The password creates the
   owner and the vault in one call (simple mode: one password; advanced: a different
   vault password). **Passkeys are registered on the server's origin**: WebAuthn binds a
   passkey to the server's host name, so the wizard shows links the server issues (its
   origin is checked) and asks the server how many keys arrived; the phone uses the
   browser's "use a phone" flow. Continuing with 0 passkeys is allowed and explained.
   TOTP is always enrolled (panel sign-in is password + code).
10. **Recovery phrase**: shown once, three random words re-typed; kept only in
    `KitMemory`. If the daemon restarted before the kit, the owner's password issues a
    new phrase (`rotate`), which is shown and checked again.
11. **Statistics**: the disclosure text (`wizard/statistics.py`) lists what is and is not
    sent; default "on" (REQ opt-out), stored on the server before any later step.
12. **Backups**: S3/B2/R2/SFTP details are checked by the server (its reason is shown
    on refusal); "no backups" needs its own explicit tick (O27).
13. **Recovery kit**: fpdf2 PDF built in memory (server URL, 24 words, restic password,
    TOTP recovery codes, SSH user and private key in cloud mode), offered as a session-
    only download, withdrawn after the form; DONE only after "I saved it"; then
    `KitMemory` is cleared. The installer never writes the PDF to disk.
14. **Local mode** (`localmode/`): Docker Desktop preflight (installed, running, Linux
    containers, Compose v2, ≥ 1.8 GB for Docker, ≥ 5 GB free disk; Windows: WSL 2),
    compose project `selfmcp` (distinct from the dev projects) with `--env-file
    ~/.selfmcp/local/local.env` (`COMPOSE_PROFILES=local`, generated once by
    `provision.local.write_local_env`), port 8765 or the next free one, `/healthz` wait,
    canonical URL `http://127.0.0.1:<port>/mcp`. Volumes are never removed.

## Review fixes (2026-12-04, independent critic)
Recorded here rather than in a new ADR: they refine decisions 9, 10, 13, 14 of this
workstream and other streams were taking the next free numbers at the same time.
15. **Local passkeys**: the setup API is on `http://127.0.0.1:<port>`, but an IP cannot
    be a WebAuthn RP ID, so the server's passkey link is on `http://localhost:<port>`.
    `HttpOwnerSetup` accepts exactly that alias (same scheme and port, no user info);
    a cloud origin never gets it. A link error never hides "Continue without a passkey"
    (the form shows "not available" and the reason). Saying "done" `MAX_TRIES` times with
    no passkey on the server is `NEEDS_USER`, never a silent zero.
16. **Recovery kit after a restart**: `KitMemory` stays process-only, but phase 13 gets
    the lost secrets back after the owner's password, typed once: a new phrase
    (`/setup/api/recovery/rotate`), the restic password shown again
    (`POST /setup/api/backup/password`) and new TOTP recovery codes
    (`POST /setup/api/totp/recovery-codes`, old ones stop working). The owner may make
    the kit without them; the PDF then says what is missing ("Backup target b2 is set,
    but its encryption password is NOT in this kit") and never "no backup target".
    The SSH line says password sign-in is off only when provisioning recorded
    `password_auth_disabled: true` in the `ssh` or `provision` phase detail.
17. **Progress inside a phase**: `FlowContext.checkpoint(state)` saves what a running
    phase already finished; when the phase then stops (`NEEDS_USER`/`FAILED`), the daemon
    keeps the checkpoint with the phase's new record instead of `step`'s pre-run state.
    The owner phase checkpoints after the phrase is confirmed and after each factor, so a
    failed TOTP no longer rotates a phrase the owner already wrote down.
18. **Windows state writes**: `Host.write_private` retries `os.replace` on
    `PermissionError` (8 tries, backoff from 20 ms) on Windows only, where the
    `status --wait` poller can hold the file open for a moment.
19. **WSL check in any language**: `wsl -l -v` rows are read by layout (`*` marker, name
    first, version last); Docker Desktop's distro or the default one on WSL 1 is
    `NEEDS_USER`; when no version can be read the preflight warns instead of passing
    silently.
20. **`start --local` from a wheel**: the wheel force-includes the deploy bundle
    (`compose.yaml`, `Caddyfile.tmpl`, `app-start.sh`, `local-bootstrap.sh`,
    `docker-user.rules`, `selfmcp.env.example`, `host/`) as `selfmcp_installer/_deploy`,
    found through `importlib.resources` before a source checkout; dev env folders are not
    shipped. There is no default `selfmcp-app:dev` any more: the image is `--app-image`,
    else the one this install wrote to `local.env`, else `RELEASE_APP_IMAGE` (unset until
    a release pins a digest) → `NEEDS_USER` naming `--app-image`. The sdist cannot be
    built (the bundle is outside the package folder); releases publish wheels.
21. **`rollback-clients`** uses WS-Migrate's `cli_rollback` when it exists, otherwise it
    runs the real `clients.rollback.rollback_clients` with a hub that has no server:
    plain entries come back, entries whose secret moved to the vault are reported with a
    hint to copy the value from the panel (a placeholder is never written), and the
    state records what is left so a later run can finish. Tested on a real config and
    backup, not a fake hook.

Rejected: making `http://localhost:<port>` the canonical Local URL. The compose stack,
`SELFMCP_PUBLIC_URL` and the client rewrite all use `127.0.0.1` (ARCH §1.3, no DNS);
only the passkey page needs the host name.

## Not done here / needs others
- Server: `/setup/api/*` (incl. `backup/password`, `totp/recovery-codes`), the passkey
  registration page it links to, `selfmcp admin setup-token` (Local mode reads it
  through `docker compose exec`), WebAuthn RP ID `localhost` for Local mode.
- Provisioning: record `password_auth_disabled` in its phase detail (decision 16).
- A published app image pinned by digest in `RELEASE_APP_IMAGE` (M5 publish, B8).
- `rollback-clients` with an owner session (vault-moved secrets come back
  automatically): needs a CLI sign-in to the server; today the owner copies them.
- The phase-providers in `migrate`, `clients`, `device`, `trash`, `scan`, `filter`
  (`phase_set.phases(ctx)`); phases 9 "verify" and 12 "connectors" have no owner yet.
- Client rewrite to the local URL with a device-bound static token (WS-Migrate).
- `make e2e-install-local`; Windows runs nothing locally (B1/B7).
