"""Release metadata step (ARCH §14.1; ADR 0074 #1, ADR 0076). Writes, signs and checks
``release.json`` (``selfmcp.release/v1``). Every subcommand prints one JSON line.

    build   --version V [--seq N] --channel stable|alpha --images images.json
            [--third-party third-party.json] --min-from N [--previous-head REV]
            [--previous prev-release.json] [--digests release-digests.json ...]
            [--changelog FILE] [--valid-days 14] [--published-at ISO] --out release.json
            Refuses tags (digests only), a missing component, a validity over 30 days, and
            migrations after the previous head that are not expand-only (the release
            gate). With --previous (the last published release.json) seq defaults to
            its seq + 1 and must be larger, the previous head is its migration_head, and
            min_from may not pass its seq. --digests are ReleaseDigests tables (what the
            app image ships: first-party connectors, curated catalog pins).
    sign    --release release.json --seed-file F --out release.json.minisig
            Signs with an Ed25519 seed (minisign "ED" format): the release workflow with
            the SELFMCP_RELEASE_KEY secret (ADR 0106), tests with a throwaway key.
    verify  --release release.json --signature release.json.minisig --key key.pub
            What the updater checks: signature over the exact bytes, then the schema.
    keygen  --out-dir DIR [--release]   a key: seed 0600 + public key. Without --release a
            throwaway test key; with it the release key (ADR 0106), made once by the owner.
    resign  --release release.json --out FILE   same release, fresh expires_at (weekly).
    notes   --tag vX.Y.Z --out FILE   that version's section of CHANGELOG.md.
    tag-info vX.Y.Z[-beta.N]   the PEP 440 version and the channel a tag publishes to.
    mirror-plan --third-party deploy/release-images.json --owner OWNER
            The GHCR copies of third-party images, by digest, for the release workflow.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VALIDITY = timedelta(days=14)


def _out(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, sort_keys=True) + "\n")


def _fail(msg: str) -> int:
    _out({"error": msg})
    return 1


def _load_images(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                             for k, v in data.items()):
        raise ValueError(f"{path.name} must map component names to image references")
    return dict(data)


def build(args: argparse.Namespace) -> int:
    from selfmcp_core.connectors.trust import ReleaseDigests
    from selfmcp_core.contracts.releases import (
        MAX_VALIDITY,
        Release,
        ReleaseError,
        parse_release,
    )
    from selfmcp_core.db import expand_only
    from selfmcp_core.db.migrate import heads
    from selfmcp_core.settings import Settings

    images = _load_images(args.images)
    if args.third_party:
        for k, v in _load_images(args.third_party).items():
            images.setdefault(k, v)
    seq, previous_head = args.seq, args.previous_head
    if args.previous:
        prev = parse_release(args.previous.read_bytes())
        seq = prev.seq + 1 if seq is None else seq
        if seq <= prev.seq:
            return _fail(f"seq {seq} is not after the previous release's {prev.seq}")
        if previous_head is not None and previous_head != prev.migration_head:
            return _fail(f"--previous-head {previous_head} is not the previous release's "
                         f"migration_head {prev.migration_head}")
        previous_head = prev.migration_head
        if args.min_from > prev.seq:
            return _fail(f"min_from {args.min_from} would strand installs of the previous "
                         f"release (seq {prev.seq})")
    if args.first:
        if args.previous:
            return _fail("--first and --previous exclude each other")
        seq = 1 if seq is None else seq
    elif seq is None or previous_head is None:
        return _fail("give --previous, or --seq and --previous-head, or --first")
    digests: dict[str, dict[str, str]] = {"connectors": {}, "catalog": {},
                                          "catalog_manifests": {}}
    for path in args.digests or []:
        d = ReleaseDigests.from_json(json.loads(path.read_text("utf-8")))
        for name, table in (("connectors", d.connectors), ("catalog", d.catalog),
                            ("catalog_manifests", d.catalog_manifests)):
            for k, v in table.items():
                if digests[name].get(k, v) != v:
                    return _fail(f"digests.{name}.{k} differs between --digests files")
                digests[name][k] = v
    if args.migration_head:
        head = args.migration_head
    else:
        found_heads = heads(Settings())
        if len(found_heads) != 1:
            return _fail(f"the migrations have {len(found_heads)} heads; merge them first")
        head = found_heads[0]
    if previous_head is None:  # --first: no install predates it, nothing migrates from
        previous_head = head
    found = expand_only.check_after(previous_head)
    if found:
        return _fail(f"migrations after {previous_head} are not expand-only: {found[0]}")
    published = (datetime.fromisoformat(args.published_at) if args.published_at
                 else datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    validity = timedelta(days=args.valid_days)
    if validity > MAX_VALIDITY:
        return _fail("validity is at most 30 days; the project re-signs before it ends")
    changelog = args.changelog.read_text("utf-8").strip() if args.changelog else ""
    rel = Release(version=args.version, seq=seq, channel=args.channel,
                  published_at=published, expires_at=published + validity,
                  migration_head=head, min_from=args.min_from, images=images,
                  digests=digests if args.digests else {},
                  changelog=changelog, next_key=(args.next_key.read_text("utf-8")
                                                 if args.next_key else None))
    raw = rel.to_bytes()
    try:
        parse_release(raw)  # the updater's own parser is the gate
    except ReleaseError as exc:
        return _fail(str(exc))
    args.out.write_bytes(raw)
    _out({"release": str(args.out), "seq": rel.seq, "version": rel.version,
          "expires_at": rel.expires_at.isoformat(), "migration_head": head,
          "digests": {k: len(v) for k, v in rel.digests.items()}})
    return 0


def resign(args: argparse.Namespace) -> int:
    """The same release (same seq, images, head) with a fresh ``expires_at``: servers
    that installed it move their expiry forward instead of freezing (ADR 0081 #5).
    ``published_at`` stays unless the 30-day limit forces it later."""
    from dataclasses import replace

    from selfmcp_core.contracts.releases import MAX_VALIDITY, parse_release

    rel = parse_release(args.release.read_bytes())
    now = datetime.now(UTC).replace(microsecond=0)
    expires = now + timedelta(days=args.valid_days)
    if expires - now > MAX_VALIDITY:
        return _fail("validity is at most 30 days")
    published = max(rel.published_at, expires - MAX_VALIDITY)
    new = replace(rel, published_at=published, expires_at=expires)
    raw = new.to_bytes()
    parse_release(raw)
    args.out.write_bytes(raw)
    _out({"release": str(args.out), "seq": new.seq, "version": new.version,
          "expires_at": expires.isoformat()})
    return 0


def _read_seed(path: Path) -> tuple[bytes, bytes]:
    """``<64 hex seed> <16 hex key id>``: the throwaway format ``keygen`` writes."""
    parts = path.read_text("utf-8").split()
    if len(parts) != 2:
        raise ValueError("seed file must hold the seed and the key id")
    return bytes.fromhex(parts[0]), bytes.fromhex(parts[1])


def sign(args: argparse.Namespace) -> int:
    from nacl.signing import SigningKey

    from selfmcp_core.contracts.releases import parse_release
    from selfmcp_updater.minisign import sign as minisign_sign

    raw = args.release.read_bytes()
    rel = parse_release(raw)
    seed, key_id = _read_seed(args.seed_file)
    text = minisign_sign(raw, SigningKey(seed), key_id, f"seq:{rel.seq}")
    args.out.write_text(text, "utf-8")
    _out({"signature": str(args.out), "seq": rel.seq})
    return 0


def verify(args: argparse.Namespace) -> int:
    from selfmcp_core.contracts.releases import (
        KeyRing,
        ReleaseError,
        check_signed,
        parse_public_key,
    )
    from selfmcp_updater.minisign import Ed25519Verifier

    try:
        rel = check_signed(args.release.read_bytes(), args.signature.read_text("utf-8"),
                           KeyRing(parse_public_key(args.key.read_text("utf-8"))),
                           Ed25519Verifier())
    except ReleaseError as exc:
        return _fail(str(exc))
    _out({"ok": True, "seq": rel.seq, "version": rel.version,
          "expires_at": rel.expires_at.isoformat()})
    return 0


def keygen(args: argparse.Namespace) -> int:
    from nacl.signing import SigningKey

    from selfmcp_updater.minisign import public_key_of

    args.out_dir.mkdir(parents=True, exist_ok=True)
    seed, key_id = secrets.token_bytes(32), secrets.token_bytes(8)
    stem, comment = (("release", "selfmcp release key") if args.release
                     else ("test-release", "selfmcp TEST release key"))
    seed_path = args.out_dir / f"{stem}.seed"
    fd = os.open(seed_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, f"{seed.hex()} {key_id.hex()}\n".encode())
    finally:
        os.close(fd)
    pub = public_key_of(SigningKey(seed), key_id).to_text(comment)
    (args.out_dir / f"{stem}.pub").write_text(pub, "utf-8")
    _out({"seed": str(seed_path), "public": str(args.out_dir / f"{stem}.pub")})
    return 0


TAG_RE = re.compile(r"^v(?P<base>[0-9]+\.[0-9]+\.[0-9]+)"
                    r"(?:-(?P<pre>alpha|beta|rc)\.?(?P<n>[0-9]+))?$")
PRE = {"alpha": "a", "beta": "b", "rc": "rc"}


def tag_info(args: argparse.Namespace) -> int:
    """``v0.1.0-beta.1`` -> version ``0.1.0b1`` (PEP 440, what ``release.json`` and the
    packages carry), channel ``alpha`` (every pre-release); ``v0.1.0`` -> ``stable``."""
    m = TAG_RE.fullmatch(args.tag)
    if not m:
        return _fail(f"tag {args.tag!r} is not vX.Y.Z or vX.Y.Z-alpha|beta|rc.N")
    pre = f"{PRE[m['pre']]}{m['n']}" if m["pre"] else ""
    _out({"version": m["base"] + pre, "channel": "alpha" if pre else "stable",
          "prerelease": bool(pre)})
    return 0


def notes(args: argparse.Namespace) -> int:
    """The ``## <tag>`` section of CHANGELOG.md (up to the next ``## ``): the GitHub
    Release notes and ``release.json``'s changelog (at most 4,000 characters)."""
    text = args.changelog.read_text("utf-8")
    m = re.search(rf"^## {re.escape(args.tag)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not m or not m.group(1).strip():
        return _fail(f"{args.changelog.name} has no section for {args.tag}")
    body = m.group(1).strip() + "\n"
    if len(body) > 4000:
        return _fail(f"the {args.tag} section is {len(body)} characters; keep it under 4000")
    args.out.write_text(body, "utf-8")
    _out({"notes": str(args.out), "chars": len(body)})
    return 0


def mirror_plan(args: argparse.Namespace) -> int:
    """``{component: {"from": "<repo>@sha256:..", "to": "ghcr.io/<owner>/mirror/<n>@.."}}``:
    a copy keeps the digest, so the release pins the GHCR copy by the same digest."""
    from selfmcp_core.contracts.releases import IMAGE_REF_RE

    plan: dict[str, dict[str, str]] = {}
    for comp, ref in _load_images(args.third_party).items():
        m = IMAGE_REF_RE.fullmatch(ref)
        if not m:
            return _fail(f"{comp}: third-party images are pinned by digest ({ref})")
        name = m["repo"].rsplit("/", 1)[-1]
        plan[comp] = {"from": ref,
                      "to": f"ghcr.io/{args.owner.lower()}/mirror/{name}@sha256:{m['hex']}"}
    _out(plan)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tools/release.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--version", required=True)
    b.add_argument("--seq", type=int)
    b.add_argument("--channel", choices=("stable", "alpha"), default="stable")
    b.add_argument("--images", required=True, type=Path)
    b.add_argument("--third-party", type=Path)
    b.add_argument("--min-from", required=True, type=int)
    b.add_argument("--previous-head")
    b.add_argument("--previous", type=Path, help="the last published release.json")
    b.add_argument("--first", action="store_true",
                   help="the very first release: seq 1 unless given, no earlier head")
    b.add_argument("--digests", type=Path, action="append",
                   help="ReleaseDigests JSON (repeatable; tables are merged)")
    b.add_argument("--migration-head")
    b.add_argument("--changelog", type=Path)
    b.add_argument("--next-key", type=Path)
    b.add_argument("--valid-days", type=int, default=DEFAULT_VALIDITY.days)
    b.add_argument("--published-at")
    b.add_argument("--out", required=True, type=Path)
    s = sub.add_parser("sign")
    s.add_argument("--release", required=True, type=Path)
    s.add_argument("--seed-file", required=True, type=Path)
    s.add_argument("--out", required=True, type=Path)
    v = sub.add_parser("verify")
    v.add_argument("--release", required=True, type=Path)
    v.add_argument("--signature", required=True, type=Path)
    v.add_argument("--key", required=True, type=Path)
    k = sub.add_parser("keygen")
    k.add_argument("--out-dir", required=True, type=Path)
    k.add_argument("--release", action="store_true",
                   help="the project's release key (release.seed/.pub): its seed goes to "
                        "the SELFMCP_RELEASE_KEY Actions secret and nowhere else (ADR 0106)")
    m = sub.add_parser("mirror-plan")
    m.add_argument("--third-party", required=True, type=Path)
    m.add_argument("--owner", required=True)
    r = sub.add_parser("resign")
    r.add_argument("--release", required=True, type=Path)
    r.add_argument("--valid-days", type=int, default=DEFAULT_VALIDITY.days)
    r.add_argument("--out", required=True, type=Path)
    n = sub.add_parser("notes")
    n.add_argument("--tag", required=True)
    n.add_argument("--changelog", type=Path, default=ROOT / "CHANGELOG.md")
    n.add_argument("--out", required=True, type=Path)
    t = sub.add_parser("tag-info")
    t.add_argument("tag")
    args = p.parse_args(argv)
    try:
        return int({"build": build, "sign": sign, "verify": verify, "keygen": keygen,
                    "mirror-plan": mirror_plan, "tag-info": tag_info,
                    "notes": notes, "resign": resign}[args.cmd](args))
    except (ValueError, OSError) as exc:
        return _fail(str(exc))


if __name__ == "__main__":
    sys.exit(main())
