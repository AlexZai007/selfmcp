# 0095 — Honest connector state, notes_delete, Security screen, full profile on the test VPS

Date: 2026-12-05. Status: accepted. Touches ARCH §5.4, §6.4, §8.3, §11 (connectors),
§13 (installer config); packages `server` (connectors, mcp_front, notes, notes_web,
guest_front, panel, approvals), `core` (infer, spaces, vault contract), `vaultd`,
`installer`; `deploy/compose.yaml`, `mk/realvps.mk`, `tests/e2e/realvps`.

## Context
A live session on the test VPS found:
1. Without the connector runtime (no orchestrator) the hub accepted npm/PyPI/docker/git/
   local sources and created instances that could never run. `connect("<name>")` then
   said "already connected" (`ready` counts as serving), `status(upstream=...)` said
   "No service 'x'" (only gateway providers were listed) and the setup page offered
   "Start setup", which answered 409 because the instance was not in a setup state.
2. A pasted catalog id (`time`) or `uvx mcp-server-time` matched nothing in inference.
3. Notes could be moved but not deleted.
4. Vault reveal was impossible: it needs a passkey and nothing in the panel registered
   one; a typed TOTP code was never offered because vaultd never received the secret
   (`totp_set` unused).

## Decision
1. **Runtime gate.** `ConnectorService.runtime_required` (on in the server, off in fakes):
   without an orchestrator, package sources are refused at draft, approve and add time
   (`NoRuntime`, outcome `no_runtime`, one clear text); remote URL connectors still work.
   A package connector added while the runtime was off (`never_installed`) is not started
   by the hub; its setup page offers "Install now" (`retry_install`).
2. **One story for connect/status/overview/search_tools.** `ConnectorFront.not_running`
   says why an instance does not serve (no runtime, never installed, tool listing failed,
   transport not built); `instance_health` adds installed instances the gateway does not
   serve. `connect` says "installed but not running: <why>" with a setup link when the
   owner can act; `status`, `overview` and an empty `search_tools(upstream=...)` show the
   state and last error. Connector providers report `health()` from their lifecycle.
   The setup page shows an idle view instead of a button that answered 409.
3. **Catalog pastes.** Inference loads the shipped curated catalog: a bare catalog id or
   its package resolves to the reviewed, pinned entry. Unpinned npm/PyPI installs are
   refused with a hint to pin a version. A model's `connect` draft links to the panel
   review page.
4. **notes_delete(path)**, effect `write`: the same per-folder rules as a full write
   (append-only folders never lose notes), one git commit per delete, restored with
   `notes_revert`. Guests get it only with a `write` grant on the path (guest-authored
   commit; the owner restores). Delete button in the notes web viewer (owner).
5. **Security screen** (`/panel/advanced/security`): register a passkey (WebAuthn
   create in the browser, verified by the app, pinned in vaultd; the first key needs the
   vault password, later keys the vault password or a `passkey.add` approval by a pinned
   key), list, rename, revoke (password or `passkey.remove` approval). "Codes for vault
   actions": vault password + current code copies the sign-in authenticator secret into
   vaultd (`totp_set`). vaultd's `status` reports `totp`; approvals offer a typed code
   for vault-verified actions (`vault.reveal`, `vault.totp`) once it is true. ARCH §5.4
   passkey-only actions stay passkey-only.
6. **Bigger hosts.** Installer config `mem_limits` (MB for app, worker, orchestrator,
   bounded) renders `SELFMCP_<NAME>_MEM_LIMIT`; compose keeps the 2 GB defaults. The real
   VPS harness gains `REALVPS_CONNECTORS=1` (runner + egress images, orchestrator, runner
   firewall, `FULL_MEM_LIMITS` app 768 / worker 384 / orchestrator 256 MB).

## Why
- Refusing up front is cheaper than an instance that looks installed and never answers.
- One health source keeps the model from contradicting itself between tools.
- Reusing vaultd's existing `totp_set` and pinning rules adds no new trust path: vaultd
  still verifies every factor itself.

## Live check (test VPS, 2 vCPU / 3.8 GB, full profile)
- Found and fixed there: the Security screen said "passkeys not available" (the panel
  took passkeys from the approvals module only when approvals or sessions were empty);
  "Allow codes for vault actions" answered 500 on a locked vault (the typed vault password
  now unlocks it first); the viewer's Delete now lands on the delete commit with Revert.
- A catalog `fetch` went paste -> panel review -> code approval -> setup -> call through
  `self`; the never-installed npm connector installed from its setup page and lists its
  tools; status/connect/overview/search_tools agreed before and after.
- Memory with two idle runners: about 1.2 GB used of 3.8 GB; app ~150 of 768 MiB.

## Tests
`tests/connectors/test_no_runtime.py`, `test_curated_paste.py`,
`tests/mcp_front/test_instance_health.py`, notes provider and guest front delete tests,
`tests/panel/test_security.py`, approvals and vaultd `totp` status tests, installer
config/render tests, `tests/e2e/realvps` (full profile check).
