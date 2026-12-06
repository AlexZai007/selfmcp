# 0106 — Releases on GHCR: CI signing key, OCI release feed, many stacks per host

Date: 2026-12-06. Status: accepted. Changes ADR 0074 #1 (who holds the key), ADR 0076 #8
(the workflow signs), ARCH §14.1. Reads ADR 0074, 0076, 0081, 0082.

## Context
The owner decided that release images are public on GHCR, so any server updates without
credentials, and that a release must be one tag away. Three things blocked that: the
release key was planned as offline hardware (B8), the release feed had no host (the repo
is private, GitHub Pages is not available on its plan, release assets redirect to another
host, which the HTTPS feed refuses), and SelfMCP Cloud runs many tenant stacks on one host
that must all update without taking the host down together.

## Decisions
1. **The release key is a GitHub Actions secret.** `tools/release.py keygen --release`
   makes an Ed25519 seed (minisign `ED` format); the seed is the `SELFMCP_RELEASE_KEY`
   secret, the owner keeps the only other copy offline (`~/.selfmcp-release/`, 0600), and
   `deploy/release-keys/release.pub` is committed. Only the signing step of `release.yml`
   and `resign.yml` reads the secret; the seed file is removed right after signing and the
   signature is checked against the committed public key before anything is published.
   Accepted risk: a compromised repository admin account could sign a release; key
   rotation (`next_key`) and threshold signing after alpha (S32) stay the way out.
2. **The feed is an OCI image.** `oci://ghcr.io/<owner>/selfmcp-feed`: one `FROM scratch`
   image per channel tag (`alpha`, `stable`) holding `release.json` and
   `release.json.minisig`. The updater pulls it with the host's Docker, copies the two files
   out of a created (never started) container and removes it and the image it replaced
   (`OciReleaseFeed`). Same registry, same anonymous access as the images; integrity stays
   the minisign signature. `https://` and `file://` feeds remain.
3. **Channels.** `vX.Y.Z-alpha|beta|rc.N` publishes to `alpha` only (version in PEP 440
   form, `0.1.0b1`); `vX.Y.Z` to `stable` and `alpha`. `seq` comes from the release the
   `alpha` feed carries (always the newest); the first release uses `build --first`.
4. **Expiry is renewed weekly.** `resign.yml` re-signs each channel's release with a fresh
   `expires_at` (same seq, images and head), so up-to-date servers never show "frozen".
5. **One updater per stack, coordinated per host.** Each stack keeps its own updater
   (same code path as a single server: own state, maintenance, snapshot, health gate,
   rollback; a broken tenant cannot block another's state). All updaters on a host mount
   the shared named volume `selfmcp-host-updates` (`HostDir`): an `apply.lock` flock lets
   one stack be in maintenance at a time (the others wait for their next tick), and a
   release proven faulty on one stack writes `bad/<seq>`, which the others refuse as
   `marked_bad` without trying it. Random apply times in the 03:00–05:00 window spread the
   rollout; the first stack to apply is the canary. `unmark` on any stack clears the host
   marker. The overlay takes the stack's compose project name instead of a fixed one.
   Rejected: a host-level updater driving every stack (a second driver, one failure
   domain for all tenants).
6. **Adopting a stack built from source.** `selfmcp-updater init --running --key F`
   records what runs now as seq 0 (its `.env` pins, the database's revision), so the first
   published release arrives as a normal guarded update with snapshot, health gate and
   rollback to the local build.
7. **Without Actions.** `tools/release-local.sh <tag>` runs the same steps from a
   workstation (buildx, the gh token with `write:packages`, the seed in
   `~/.selfmcp-release/`).
8. **PyPI stays off** until the owner registers trusted publishers and sets
   `SELFMCP_PYPI_ENABLED=true` (docs/RELEASING.md).

## Note (2026-12-06): fresh installs take the signed release
A prod cloud install with no image settings resolves the release itself
(`selfmcp_installer.provision.release`): it reads the feed on the owner's computer with
the registry HTTP API (anonymous token, index, blob checked against its sha256; no Docker
needed there), verifies the minisign signature with `cryptography` against the
`release.pub` shipped in the wheel, refuses expired metadata and an alpha release on the
stable channel, then pins every image by digest, turns the connector profile on (the
runner images are published), sets `SELFMCP_UPDATER_FEED` to the same feed and runs
`selfmcp-updater init --release --signature --key --channel` with those exact files
(step `updater_init`, after the stack is healthy; skipped once the updater has a state).
Feed problems stop the install before the server is touched: unreachable is `NEEDS_USER`
(retry), a bad signature or expiry is `FAILED`. Explicit images (`--app-image`,
`--provision-settings` from `make vps-install`) and `env=fakevps` keep deploying what they
are given, unless a `release_feed` is named. `make cloud-install CLOUD_RELEASE=1` uses the
same verified release for the cloud host and `release.env`. Rejected: resolving on the
server with its Docker (fails only after hardening it, and the laptop could not show the
release before asking for a password); a new dependency on pynacl in the installer.

## Open
- GHCR packages are private when first pushed from a private repository; their
  visibility is switched to public once per package in the GitHub UI (no API exists).
- Artifact attestations (SLSA provenance) run once the repository is public.
- The fixed `selfmcp-bridge-sockets` volume name in `compose.yaml` is shared by every stack
  on a host; tenant stacks with connectors need a per-project name (SelfMCP Cloud).
