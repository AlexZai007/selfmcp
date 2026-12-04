# Release keys

Public minisign keys the updater trusts (ARCH §14.1, ADR 0074, ADR 0076).

- No secret key is ever committed. The release key is offline and hardware-backed (PLAN B8);
  it signs `release.json` on the offline machine:
  `minisign -S -s <key> -m release.json -t "seq:<N>"`.
- The installer writes the current public key into the updater's state at `updater init`.
- Rotation: a release carries `next_key`; after it applies, the updater trusts the new key
  and keeps the old one until the next rotation.
- Tests make a throwaway key at test time: `tools/release.py keygen --out-dir <tmp>`.
- The public key file (`release.pub`) is added here when B8 is done.
