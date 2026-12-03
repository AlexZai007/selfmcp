# modules/approvals (WS-Approve, M3)

Purpose: the human-only approval factor (ARCH §5.4, §5.6 IMP-9, §7.1; ADR 0040, 0045).
An approval is a passkey assertion with user verification, or a typed TOTP code. No
cookie, session, link or button press is a proof.

Interface (`get_module(ctx)` -> `ApprovalsModule`; slots `approvals`, `panel_sessions`):
- `service` = `Approvals` (`contracts.approvals.ApprovalService`): `challenge` ->
  `verify` -> `consume`; attempts are reserved before the check (5 per challenge; TOTP
  serialized, locked across challenges); vault actions keep the proof for vaultd and are
  passkey-only; with a vault a passkey must also pass `approval_verify` (fail closed).
- `passkeys` = `auth.passkeys.Passkeys`: registration, assertion, sign-in ceremony, PRF
  salts, vault pinning (`add(new, password=|approval=)`), `unlock_vault`, `enroll_prf`.
- `GET/POST /i/<id>` (`routes.py`, `page.py`): approve page. POST needs `Origin` = own
  origin, `Sec-Fetch-Site: same-origin`, the page's CSRF token (cookie + challenge bound)
  and a proof. Never asks for a password.
- `subjects` (`subjects.py`): what `<id>` can be. Built in: outbox draft `d_...` (one row
  per argument, recipients first; preview `fields` or `args`), connector install, update
  proposal `u_<uuid>` (`egress.widen` on a higher mode or a new host), owner requests
  `a_...` from `requests.create(action, params)`. Add more with `subjects.add(subject)`.
- `GET/POST /i/login` (`login.py`): passkey sign-in -> `sessions` (`PanelSessions`,
  `sessions.py`); unlocks the vault with PRF, or enrolls the passkey for it.
- `watch` (`network.py`): wraps `token_verifier`; a token used from a new /24 or /48 is
  raised once (`alerts()`, `acknowledge()`, Inbox + notify kind `auth.new_network`).
- Settings `SELFMCP_APPROVALS_{STORE,RP_ID,VERIFY_PER_IP_PER_MIN,NETWORK_ALERTS,VAULT_TOTP}`.
  Stores: Postgres (`approval`, `passkey`, `panel_session`, `connection_network`), or
  memory with `SELFMCP_USE_FAKES=1` (refused in prod).

Test (Chromium: `make playwright-install`; Postgres half: `SELFMCP_TEST_DATABASE_URL=...`):
`uv run pytest packages/server/tests/approvals tests/integration/approvals -q`
