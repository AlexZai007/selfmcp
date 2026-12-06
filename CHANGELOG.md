# Changelog

Each release has a section named after its tag. The release workflow copies the section
into the GitHub Release and into the signed `release.json` that servers read
(docs/RELEASING.md). Pre-releases (`-alpha.N`, `-beta.N`, `-rc.N`) go to the `alpha`
channel only; `vX.Y.Z` goes to `stable` and `alpha`.

## Unreleased

- `selfmcp-install` in a terminal now asks where to install: a server over SSH (address,
  user, port, then the SSH password typed hidden or a key from `~/.ssh`), this machine
  as the server, or only this computer; then an optional domain, a summary and a
  confirm. Flags still skip the questions; without a terminal `start` names the flags.
- New `start --here`: run the installer on the VPS itself. It checks the machine
  (Linux, root, public IP, an SSH key for your login, else `--owner-key`), provisions
  over the server's own SSH and prints an `ssh -L` tunnel command and a link to open
  the installer window from your computer. Options `--public-ip`, `--owner-key`,
  `--domain`.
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
