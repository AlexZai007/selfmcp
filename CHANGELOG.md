# Changelog

Each release has a section named after its tag. The release workflow copies the section
into the GitHub Release and into the signed `release.json` that servers read
(docs/RELEASING.md). Pre-releases (`-alpha.N`, `-beta.N`, `-rc.N`) go to the `alpha`
channel only; `vX.Y.Z` goes to `stable` and `alpha`.

## v0.1.0-beta.1

First public beta.

- One remote MCP endpoint for every AI client: profile, notes, skills, upstream MCP
  servers, messengers, vault, analytics.
- Installer (`selfmcp-install`): your VPS or this computer, one owner sign-in, every
  local AI client configured.
- Owner panel, guest sharing, approvals, encrypted vault (vaultd), connectors in
  sandboxed runners behind an egress proxy.
- Signed releases on GHCR; servers check daily and update themselves in a night
  window, with a database snapshot, a health gate and automatic rollback.
- Nightly encrypted backups (restic), export and import.
