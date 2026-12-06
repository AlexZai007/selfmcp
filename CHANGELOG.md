# Changelog

Each release has a section named after its tag. The release workflow copies the section
into the GitHub Release and into the signed `release.json` that servers read
(docs/RELEASING.md). Pre-releases (`-alpha.N`, `-beta.N`, `-rc.N`) go to the `alpha`
channel only; `vX.Y.Z` goes to `stable` and `alpha`.

## Unreleased

- A fresh server install with no image options now installs the latest signed release:
  the installer verifies the release feed with the shipped key (refusing a bad signature
  or expired metadata before the server is touched), pins every image by digest, turns
  on the connector runtime and starts the updater on the release channel at that
  release. New options `--release-feed`, `--release-channel`.
- `make vps-install-release`; `make cloud-install CLOUD_RELEASE=1` takes the cloud host
  and tenant images from the same signed release (`CLOUD_RELEASE=build` builds them).
- The README's agent install runs the installer from the repository (git URL) until it is
  on PyPI.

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
