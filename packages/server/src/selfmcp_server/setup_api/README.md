# setup_api/

Purpose: the server side of the installer (ADR 0071, 0072): owner setup with a setup
token, the installer's owner sign-in, and the `InstallerApi` calls of phases 8-12.

Interface (`/setup/api`, JSON, `Cache-Control: no-store`, errors `{error, reauth?}`):
- Setup token (`selfmcp admin setup-token`, 2 h, one live, hash only in
  `<secrets>/setup-token.json`): `status`, `owner`, `totp`, `totp/confirm`, `statistics`,
  `backup` (each step once; a set backup target is never replaced). The token is used up
  when the last step is done; a later token answers `status` and the password-checked
  `backup/password`, `totp/recovery-codes`, `recovery/rotate` only. `passkey-link` gives
  a one-time link to `/setup/passkey/<token>` (`passkey_page.py`, ADR 0108);
  `recovery/rotate` makes a new 24-word phrase in vaultd, the old one stops working.
- `POST session`: owner password + fresh authenticator code -> installer session
  (memory only, 8 h; unlocks the vault); `DELETE session` signs out.
- Session: `devices`, `devices/{id}/tokens`, `vault/items/read` need a sign-in under 1 h
  from the same address (else 401 `reauth`); each sign-in approves one device, one helper,
  one check token and one token per AI client, once each; tokens only for devices this
  installer registered (ADR 0004 #3). `vault/items`, `vault/documents`, `drafts` (owner
  channel, connector refs only, no plain secrets), `connections`, `PUT files`,
  `manifest`, `backup/status`.
- `content.py` places uploads: `vaults/<v>/...` -> notes, `skills/<name>/...` -> skills
  root (never over a file the owner changed), the rest -> notes `imported/`.
- Bookkeeping in `<data>/setup/state.json` (refs, paths, hashes, choices; never values).

Test: `uv run pytest packages/server/tests/setup_api -q`; the whole install against it:
`packages/installer/tests/flow/test_whole_install_server.py`, `make e2e-install`.
