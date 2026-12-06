# Releasing

How a release is cut, how servers pick it up, and how to stop or undo one. Design: ARCH
§14.1, ADR 0074, 0076, 0081, 0106.

## Cut a release (one command)

1. Add a section for the tag to `CHANGELOG.md` (`## v0.1.0-beta.2`, a few lines; it becomes
   the GitHub Release notes and the changelog servers show in the panel). Commit, push,
   wait for CI on `main` to be green.
2. Tag and push:

   ```sh
   make release TAG=v0.1.0-beta.2
   ```

   It checks the tree is clean, `main` equals `origin/main`, CI passed on that commit and
   the changelog section exists, then pushes an annotated tag.
3. The tag runs `.github/workflows/release.yml`:
   - every image (`app`, `vaultd`, `updater`, `backup`, `runner-python`, `runner-node`,
     `egress-proxy`, and when the tag has them `cloud`, `front-caddy`, `telemetry-collector`) for linux/amd64 and linux/arm64 to
     `ghcr.io/<owner>/selfmcp-<component>:<tag>`; Postgres and Caddy copied to
     `ghcr.io/<owner>/mirror/...` by digest;
   - `release.json`: digests only, `seq` = the previous release's + 1, the expand-only
     migration gate, valid 14 days; signed with the `SELFMCP_RELEASE_KEY` secret and
     verified against `deploy/release-keys/release.pub`;
   - the feed image `ghcr.io/<owner>/selfmcp-feed:alpha` (and `:stable` for `vX.Y.Z`);
   - a GitHub Release with the notes, the image list, `release.json` and its signature.

Tags: `vX.Y.Z-alpha.N`, `-beta.N`, `-rc.N` are pre-releases and go to the **alpha**
channel only; `vX.Y.Z` goes to **stable** and alpha. Re-running the workflow for an
existing tag (Actions → release → Run workflow) publishes it again with the next `seq`.

### Without GitHub Actions

When Actions cannot run (billing, outage), publish from a workstation:

```sh
gh auth refresh -h github.com -s write:packages   # once: lets gh push to GHCR
tools/release-local.sh v0.1.0-beta.2
```

Same steps and outputs; it signs with `~/.selfmcp-release/release.seed`. amd64 images are
emulated on an Apple-silicon Mac (slow, ~20-40 min for all images).

## How servers pick it up

- Each server's updater (`compose.updater.yaml`) reads `oci://ghcr.io/<owner>/selfmcp-feed`
  (`SELFMCP_UPDATER_FEED`), tag = its channel. No credentials: the packages are public.
- Once a day it pulls the feed image, verifies the signature with the key it trusts, and
  plans the release at a random moment in the server's 03:00–05:00 window (stable: not
  before 72 h after publication). At that moment: maintenance on → database dump → pull →
  expand-only migrate → up → health gate (clients stay signed in) → maintenance off.
  Any failure rolls back to the previous digests; a release proven faulty is marked bad.
- Several stacks on one host (SelfMCP Cloud): one updater per stack; only one stack is
  in maintenance at a time, and a release that failed on one stack is skipped by the
  others (`selfmcp-host-updates` volume, ADR 0106).
- The owner sees it in the panel (Updates): waiting release with changelog, **Update now**,
  **Hold**, history. From a shell on the server, in the stack folder:

  ```sh
  docker compose exec updater selfmcp-updater status
  docker compose exec updater selfmcp-updater check       # check now, apply in the window
  docker compose exec updater selfmcp-updater apply-now   # check now and apply now
  ```

- Release metadata is re-signed every Monday (`resign.yml`), so an up-to-date server never
  reports "updates frozen". If it does, the feed was not renewed for 14 days.

## Put a server on the release channel

**New installs** take the release themselves (ADR 0106 note): `selfmcp-install start
--host ...` with no image options reads `oci://ghcr.io/<owner>/selfmcp-feed` (channel
`alpha` during the beta; `--release-feed`, `--release-channel` override), verifies
`release.json` with the `release.pub` shipped in the installer (`deploy/release-keys/`,
in the wheel as `_deploy/release-keys/`), refuses it when expired, and deploys every
image by digest with the connector profile. It points the updater at the same feed and
runs `selfmcp-updater init` with those exact files (`/opt/selfmcp/release/`), so the
server is on the channel at that release's seq with nothing left to apply. Check what a
new install would get: `uv run python -m selfmcp_installer.provision release`.
Consequence: an expired feed stops new installs too, so keep re-signing.

**SelfMCP Cloud**: `make cloud-install CLOUD_RELEASE=1` verifies the same release and
passes its digests to the host (control plane, front proxy, collector) and to
`/opt/selfmcp-cloud/release.env` (app, vaultd, postgres, orchestrator, runners, egress);
the host and the provisioner pull them from GHCR. The owner's adopted stack keeps its
own updater; console rollouts and the updater both move it to release digests.

A server built from source (images tagged `:dev` or similar) is adopted once:

```sh
cd /opt/selfmcp
# overlay + feed + token in .env, then start the updater
cp <repo>/deploy/compose.updater.yaml .
echo "SELFMCP_UPDATER_FEED=oci://ghcr.io/<owner>/selfmcp-feed" >> .env
echo "SELFMCP_UPDATER_IMAGE=ghcr.io/<owner>/selfmcp-updater@sha256:..." >> .env  # from the release
echo "SELFMCP_UPDATER_TOKEN=$(openssl rand -hex 24)" >> .env
# add :compose.updater.yaml to COMPOSE_FILE, then
docker compose up -d updater app
docker compose cp <repo>/deploy/release-keys/release.pub updater:/tmp/release.pub
docker compose exec updater selfmcp-updater init --running --key /tmp/release.pub --channel alpha
docker compose exec updater selfmcp-updater apply-now
```

`init --running` records what runs now as seq 0; `apply-now` then moves it to the
published release through the full guarded sequence (dump, health gate, rollback).

## Stop or undo a release

- **Stop the rollout**: hold on servers you control (`selfmcp-updater hold on`, or the
  panel's Hold), then publish a fixed release. A release that failed its health gate on a
  server is already marked bad there (and for the other stacks of that host).
- **Undo on a server**: updates never go backwards (`seq` only grows). Publish the previous
  code as a new tag (e.g. revert the commits, tag `v0.1.0-beta.4`); servers move to it as a
  normal update. The database stays (expand-only migrations: old code runs on the newer
  schema).
- **A server stuck in maintenance** (its rollback failed): `selfmcp-updater resume`.
- **Try a bad-marked release again**: `selfmcp-updater unmark <seq>`.
- **Withdraw a release from the feed**: not possible by pointing the feed back (a lower
  seq is refused as a downgrade); publish a new release instead.

## Keys

- Public key: `deploy/release-keys/release.pub` (committed). Private seed: the
  `SELFMCP_RELEASE_KEY` Actions secret and the owner's offline copy
  `~/.selfmcp-release/release.seed` (0600). Never commit it.
- Rotate: `tools/release.py keygen --release --out-dir <new>`, publish one release built
  with `--next-key <new>/release.pub` signed by the current key, then replace the secret
  and the committed public key. Servers trust the new key after applying that release.
- Lost or leaked seed: rotate as above with the old key if you still have it; otherwise
  servers must be re-initialised with the new key (`selfmcp-updater init`).

## PyPI (owner, once)

`publish.yml` builds and uploads `selfmcp-core`, `selfmcp-device-helper` and
`selfmcp-installer` on a tag, with no stored token (Trusted Publishing). It is off until:

1. On pypi.org (signed in, 2FA on): Account → Publishing → **Add a new pending
   publisher**, three times (project names `selfmcp-core`, `selfmcp-device-helper`,
   `selfmcp-installer`): owner `AlexZai007`, repository `selfmcp`, workflow `publish.yml`,
   environment `pypi`.
2. On GitHub (repository public, or a plan with environments): Settings → Environments →
   **New environment** `pypi` (optionally required reviewers = yourself).
3. `gh variable set SELFMCP_PYPI_ENABLED -b true -R AlexZai007/selfmcp`, and bump the
   three packages' `version` to the tag's PEP 440 form (`0.1.0b2` for `v0.1.0-beta.2`)
   before tagging. The next tag publishes them.
