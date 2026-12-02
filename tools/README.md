# tools/

Repo maintenance scripts (not shipped).

| Script | Purpose | Run |
|---|---|---|
| `check_licenses.py` | Licence gate: fails on licences incompatible with AGPL-3.0-only (SSPL, BUSL, non-commercial, GPL-2.0-only, proprietary) | `make licenses` |
| `denylist_check.py` | Personal-term deny-list from a file kept outside the repo (`$SELFMCP_DENYLIST` or `~/.config/selfmcp/denylist.txt`); prints only entry numbers, never terms | pre-commit hook; `--all` for the whole tree |

Spikes from WS-V go to `tools/spikes/` (owned by WS-V).
