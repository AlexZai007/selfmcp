# device/ (WS-Migrate)

Purpose: register this computer as a device with scanned facts and install the optional
device helper (ARCH §5.5, §13.3 rows 8 and 10; ADR 0020 #30, ADR 0065).

Interface:
- `hub.HubApi` (Protocol): owner-session calls the installer needs from the server
  (`register_device`, `issue_token`, `put_secret`, `read_secret`, `create_draft`,
  `connections`); `OwnerSession`; `check_binding(token, device_id, purpose)` refuses a
  token not bound to the device or a helper token whose scopes are not exactly
  `{device:facts}`.
- `facts.collect_facts(os, findings, local_mcps, shell=, os_version=)`: names only,
  `safe_fact_value` + closed lists.
- `helper_install.install_helper(...)` / `uninstall_hook(home)`: copies
  `packages/device-helper` `helper.py` to `~/.selfmcp/device-helper/` with an owner-only
  token and adds one Claude Code `SessionStart` hook (other hooks kept).

Not here: the HTTP client for `HubApi` and the server routes (see ADR 0065 shared changes).

Test: `uv run pytest packages/installer/tests/device -q`.
