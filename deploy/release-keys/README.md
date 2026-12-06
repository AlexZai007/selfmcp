# Release keys

Public minisign keys the updater trusts (ARCH §14.1, ADR 0074, ADR 0076, ADR 0106).

- `release.pub` is the release key. Its Ed25519 seed is the `SELFMCP_RELEASE_KEY`
  GitHub Actions secret; only the signing step of `release.yml` and `resign.yml` reads
  it, and both check the signature against this file before publishing. The owner keeps
  the only other copy offline. No secret key is ever committed.
- Verify a published release by hand:
  `uv run python tools/release.py verify --release release.json --signature release.json.minisig --key deploy/release-keys/release.pub`
  (or `minisign -Vm release.json -p deploy/release-keys/release.pub`).
- The installer writes this key into the updater's state at `selfmcp-updater init`.
- Rotation: a release carries `next_key`; after it applies, the updater trusts the new key
  and keeps the old one until the next rotation (docs/RELEASING.md).
- Tests make a throwaway key at test time: `tools/release.py keygen --out-dir <tmp>`.
