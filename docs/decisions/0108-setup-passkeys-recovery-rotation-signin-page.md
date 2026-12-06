# 0108 — Passkeys and a new recovery phrase from the installer, a new MCP sign-in page

Context: the first real install (2026-12-06) hit three server gaps. The installer's
"Passkeys" step could not work: `POST /setup/api/passkey-link` always answered 409
(ADR 0071 #8). "Make a new recovery phrase" was a dead end: `POST /setup/api/recovery/rotate`
always answered 409, because vaultd had no call for it. The MCP sign-in page (OAuth
consent) looked unfinished and asked for the password and a code even when the owner had a
passkey. One upload with a long Cyrillic name answered HTTP 500.

## Decision

1. **Passkey link.** `POST /setup/api/passkey-link {device: laptop|phone}` (setup token,
   setup still open) returns `{url}` = `<server origin>/setup/passkey/<token>`. The token
   is random, kept as a SHA-256 in `state.json`, valid 30 minutes, used up by the first
   passkey added with it (at most 20 live links). A server reached by an IP address
   answers 409 with "continue without a passkey" (WebAuthn needs a host name).
2. **Passkey page** `GET /setup/passkey/<token>`: WebAuthn registration on the server's own
   origin through the approvals module's `Passkeys` (user verification required, resident
   key). `laptop` asks for the built-in authenticator (`authenticatorAttachment:
   platform`, Touch ID / Windows Hello), `phone` for a phone over the browser's QR code
   (`cross-platform`, hint `hybrid`). The page asks for the vault password (the owner
   password in simple mode), because vaultd pins a passkey only with it. `POST` (JSON,
   same origin only) verifies, pins in vaultd and stores the row; the wizard sees it in
   `status.passkeys`. A wrong password answers 403 with `pending`, the verified passkey
   signed for 5 minutes, so a retry does not make a second passkey on the device. Strict
   CSP with a nonce, `no-store`, `Referrer-Policy: same-origin`.
3. **New recovery phrase.** New vaultd call `rotate_recovery(password)` (app role, vault
   initialized, locked is fine): a new 24-word phrase wraps the same vault key and replaces
   the old wrap, so the old phrase stops opening the vault; items, passkey PRF wraps and
   the wrapped backup key stay valid. `POST /setup/api/recovery/rotate {password,
   vault_password?}` checks the owner password, then vaultd checks the vault password
   (`vault_password` is required in advanced mode, else the owner password). The phrase is
   returned once and scrubbed from logs. Old exports made with the old phrase still open
   with it (they carry their own wrap).
4. **MCP sign-in page.** One look for the consent page, the device picker, the error page
   and the passkey page (`auth/page_style.py`): white or near-black, one blue, system
   font, light and dark, one column that fits a phone. The heading says who asks ("Claude
   Code wants to connect to your SelfMCP"; an unverified app is "An app that calls itself
   ..."), the three presets are cards that say what each allows, Approve and Cancel are
   always visible. When the owner has a passkey (approvals module on) the page offers
   "Approve with passkey" first (a nonce'd script, the login ceremony of `Passkeys`, the
   key must be pinned in vaultd); password + authenticator code stay one click away and
   work without JavaScript. A passkey consent records factor `passkey`, and a device made
   on step 2 is `approved_by=passkey`.
5. **One bad file is a 4xx with a reason.** Every name part over 255 bytes is refused up
   front; the skills writer uses a short temp name; any `OSError` while storing one file
   (a file where a folder is needed, a full disk, permissions) becomes 400 (507 for a full
   disk) with a plain reason, and temp files are removed. The manifest leaves an
   unreadable file out instead of failing.

## Contract changes (backward compatible)

- `POST /setup/api/passkey-link`: now answers 200 `{url}`; errors as before (`{error}`).
- `POST /setup/api/recovery/rotate`: new optional `vault_password`; answers 200
  `{recovery_phrase}` (24 words).
- New pages `GET/POST /setup/passkey/<token>` (browser only).
- vaultd RPC: new `rotate_recovery` (`docs/schemas/vaultd-rpc.md`). An older vaultd
  answers "unknown method", which the setup API reports as 409 "update the server".
