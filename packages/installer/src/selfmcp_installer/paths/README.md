# installer/paths

Purpose: where each scanned source lives on macOS and Windows (ARCH §13.5, §13.9), the
hard excludes (transcripts, Codex sessions, `~/.selfmcp`) and the iCloud/OneDrive sync
roots. Data plus a resolver; no scanning here.

Interface: `resolve(os, env) -> Resolved[]` (`.matches()` globs the existing paths),
`bases(os, env)`, `excluded_by(path, os, env)`, `sync_root_of(path, os, env)`,
`fixture_env(os, home)`. The env map (`HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`,
`CODEX_HOME`, `OneDrive`) is always passed in, so both tables run on any host.
`verify=True` marks paths ARCH lists as *(verify)*: confirm on a real machine (B7).

`host.py`: `long_path` (`\\?\` for long Windows paths), placeholder bits (OneDrive
Files On-Demand attributes, macOS dataless flag, `.icloud` stubs), `permission_fix`;
all take the OS name, so Windows rules are tested on any host.

Owner: WS-Scan (skeleton by the M5 foundation, ADR 0061).

Test: `uv run pytest packages/installer/tests/paths -q`.
