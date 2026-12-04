"""Reproducible image check (ADR 0070): build an image twice without the layer cache and
compare the file systems the two builds produce.

    uv run python tools/image_repro.py deploy/images/app.Dockerfile [packages/vaultd/Dockerfile]

Each build is exported (``docker create`` + ``docker export``) and fingerprinted: every
path with its type, mode, owner, size, link target and SHA-256 of the content. File times
are left out: this Docker's BuildKit (0.11) cannot rewrite layer timestamps (that needs
0.13 ``rewrite-timestamp``), so image digests still differ; the content must not.
The images are tagged ``selfmcp-repro-<name>:a|b`` and removed afterwards (the check's own
throwaway tags only). Fingerprints and the diff go to ``build/image-repro/``.
"""
# Dev tool: runs local uv/docker/git with fixed arguments.
# ruff: noqa: S603, S607

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build" / "image-repro"
# Files the container runtime writes into every container (not part of the image build).
RUNTIME = {"etc/hostname", "etc/hosts", "etc/resolv.conf", ".dockerenv"}


def _run(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), check=True, text=True, **kw)


def fingerprint(stream: IO[bytes]) -> dict[str, list[Any]]:
    """Path → [type, mode, uid, gid, size, link, sha256] of a ``docker export`` tar."""
    out: dict[str, list[Any]] = {}
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for m in tar:
            name = m.name.lstrip("./")
            if name in RUNTIME:
                continue
            digest = ""
            if m.isfile():
                fh = tar.extractfile(m)
                h = hashlib.sha256()
                if fh is not None:
                    for chunk in iter(lambda fh=fh: fh.read(1 << 20), b""):  # type: ignore[misc]
                        h.update(chunk)
                digest = h.hexdigest()
            out[name] = [m.type.decode(), m.mode, m.uid, m.gid, m.size, m.linkname, digest]
    return out


def build_and_fingerprint(dockerfile: str, tag: str) -> dict[str, list[Any]]:
    _run("docker", "build", "-q", "--no-cache", "-f", dockerfile, "-t", tag, str(ROOT),
         stdout=subprocess.DEVNULL)
    cid = _run("docker", "create", tag, capture_output=True).stdout.strip()
    try:
        proc = subprocess.Popen(["docker", "export", cid], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        fp = fingerprint(proc.stdout)
        if proc.wait() != 0:
            raise RuntimeError("docker export failed")
        return fp
    finally:
        _run("docker", "rm", cid, stdout=subprocess.DEVNULL)


def diff(a: dict[str, list[Any]], b: dict[str, list[Any]]) -> list[str]:
    lines = [f"only in first: {p}" for p in sorted(a.keys() - b.keys())]
    lines += [f"only in second: {p}" for p in sorted(b.keys() - a.keys())]
    lines += [f"differs: {p}: {a[p]} != {b[p]}" for p in sorted(a.keys() & b.keys())
              if a[p] != b[p]]
    return lines


def check(dockerfile: str) -> list[str]:
    name = Path(dockerfile).parent.name if Path(dockerfile).name == "Dockerfile" else (
        Path(dockerfile).name.split(".")[0])
    tags = [f"selfmcp-repro-{name}:a", f"selfmcp-repro-{name}:b"]
    try:
        first, second = (build_and_fingerprint(dockerfile, t) for t in tags)
    finally:
        subprocess.run(["docker", "image", "rm", "-f", *tags], capture_output=True)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(first, sort_keys=True, indent=0))
    found = diff(first, second)
    (OUT / f"{name}.diff").write_text("\n".join(found) + "\n")
    print(f"{dockerfile}: {len(first)} paths, {len(found)} differences")
    for line in found[:40]:
        print("  " + line)
    return found


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    bad = [d for d in argv if check(d)]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
