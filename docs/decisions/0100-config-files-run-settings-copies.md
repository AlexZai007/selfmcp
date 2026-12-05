# 0100 — Config files, run settings after install, copies and a data folder per MCP

Date: 2026-12-05. Status: accepted. Touches REQUIREMENTS principle #1, ARCH §4.7, §4.8,
§4.11; packages `core` (`connectors.runconf`, `infer`), `orchestrator` (models, bodies,
mapping, engine `clear_volume`, API), `bridge` (`write_files`), `server` (connectors
`runsettings`, `review`, `front`, `runner`, `module`; `mcp_front` `connect`; panel MCP page
and review page, strings, `panel.js`, `panel.css`).

## Context
The owner tried a third-party mail MCP that reads a config file listing several
mailboxes. `self` could pass only command, args and env to a runner, so only one mailbox
(through env) worked: a local client config could do more than `self`. That breaks
principle #1 (no difference from local MCPs).

## Decision
1. **Run settings per copy** (`selfmcp_core.connectors.runconf.RunConf`, stored in the
   instance config under `__run`, never a secret value): own args (or the package's),
   plain env, env kept in the vault (`env_<name>` slots), config files. The vault slot
   lookup includes these per-instance slots, so each copy has its own values.
2. **Config files** are mounted read-only under `/config`: the orchestrator passes each as
   `SELFMCP_BRIDGE_FILE_<n>` (path + base64; at most 8 files of 64 KB, so every env string
   stays under the kernel's 128 KB), the bridge writes them as root into a tmpfs mounted
   `gid=10001,mode=2750` (no CAP_CHOWN needed; files 0440) before it starts the MCP and
   never passes those variables on. The run spec label excludes files. A file whose text
   holds secrets (the existing secret filter over JSON/YAML/TOML/INI/.env, PEM keys) or
   that the owner marks secret goes to the vault as the copy's `file_<name>` slot; the
   values inside are registered with the app and orchestrator log scrubbers.
3. **Paste parity**: a local path to a config-like file (by extension) in args
   (`--config ~/x.json`, `--config=...`, a bare path) or an env value becomes
   `/config/<name>` in the draft and a "files it reads" item. A folder path still keeps
   the entry on the device. The owner pastes or uploads each file on the review page; the
   AI passes `connect(service=<entry>, files=[{path, content}])` in the same call (the
   tool description says to read the file locally). Without the content, `connect`
   answers which files to send instead of installing a broken MCP.
4. **Editable after install** (panel MCP page "Command, variables and files", and
   `connect(action=configure|copy|clear_data)` under `mcp.update` / `mcp.add`): args,
   env (a secret-looking name or value goes to the vault by itself), files (replace,
   remove), each change audited by name only and the MCP restarted (an idle on-demand one
   starts with them on the next call). Errors are plain sentences ("A file goes under
   /config/ ...", "HOME is set by SelfMCP itself", "the file X has no content yet: add it
   on the MCP page").
5. **Copies**: "Add copy" (panel, asks for the factor like an install) or
   `connect(action=copy, name=...)` adds another instance of the same connector with its
   own name, tools, data folder and vault values; plain settings are copied, vault ones
   are listed as missing until set. The connector becomes `instances: multiple`.
6. **Data folder**: every runner gets the volume `mcpdata` at `/data/mcp` as `HOME`
   (`SELFMCP_DATA_DIR` too), 1 GB, kept across restarts and updates. The MCP page shows
   its size; "Clear" (with an explicit acknowledgement) stops the MCP, copies the volume
   to the server trash, verifies and only then removes it (never delete user data).

## Why
- Per-instance settings keep one installed package for several accounts and need no
  schema migration (the instance config is already JSON).
- Writing files in the bridge keeps secrets off disk (tmpfs) and out of labels; the env
  route is the same trust boundary as `secret_env` today.
- The simple default (detect and vault automatically, restart by itself) with the safe
  option one tick away follows principle #1.

## Not done
Files larger than 64 KB (use the data folder), binary files, per-copy network settings
(network stays per connector), editing the command itself (the package decides it).

## Tests
`packages/core/tests/connectors/test_placement.py` (folder vs file),
`packages/server/tests/connectors/test_config_files.py` (paste with a file path + the
file from the AI in one call, both accounts, file in the secret store and in no draft,
config, audit or log; copies; configure; clear; plain errors; review page path),
`packages/server/tests/panel/test_mcp_vault_permissions.py` (forms),
`packages/orchestrator/tests/test_engine.py` (env, tmpfs, label, clear into the trash),
`packages/bridge/tests/test_files.py`, `tests/integration/runners/test_config_files.py`
(real Docker: read-only file, both accounts, no secret in labels or logs, data folder
survives a restart and clears into the trash).
