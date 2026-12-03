"""Volume helpers run by the orchestrator in short-lived helper containers (ARCH §4.1, §4.7).

  prep <dir> <uid> <mode> [<sub>...]  create <dir>/<sub> owned by uid with octal mode
  copy-verify <src> <dst>       copy a tree, then compare sha256 manifests of both sides
  usage <dir>                   total size in bytes (stops at USAGE_MAX_FILES entries)
  put <file>                    atomically write base64 ``SELFMCP_PUT_B64`` to <file> (0644)

FIFOs, sockets and device nodes are never opened or copied: both manifests record them as
``special:<type>`` so a connector cannot make its own data unremovable. Each prints one JSON
line. Nothing here deletes: the orchestrator removes a volume only
after ``copy-verify`` reported ``verified: true`` (never delete user data, ADR 0020 #35).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

USAGE_MAX_FILES = 1_000_000


def special_kind(mode: int) -> str | None:
    """None for regular files, directories and symlinks; else the special file's type."""
    if stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return None
    for test, name in ((stat.S_ISFIFO, "fifo"), (stat.S_ISSOCK, "socket"),
                       (stat.S_ISCHR, "char"), (stat.S_ISBLK, "block")):
        if test(mode):
            return name
    return "other"


def manifest(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                out[rel] = "link:" + os.readlink(p)
                continue
            kind = special_kind(st.st_mode)
            if kind:
                out[rel] = "special:" + kind
                continue
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 16), b""):
                    h.update(chunk)
            out[rel] = h.hexdigest()
    return out


def prep(d: str, uid: str, mode: str, subs: list[str]) -> dict[str, object]:
    base = Path(d)
    targets = [base / s for s in subs] if subs else [base]
    for t in targets:
        if ".." in t.relative_to(base).parts:
            raise ValueError("bad sub path")
        t.mkdir(parents=True, exist_ok=True)
        os.chown(t, int(uid), int(uid))
        t.chmod(int(mode, 8))
    return {"ok": True}


def copy_verify(src: str, dst: str) -> dict[str, object]:
    s, d = Path(src), Path(dst)
    if d.exists() and any(d.iterdir()):
        raise ValueError("destination is not empty")
    specials: dict[str, str] = {}

    def ignore(dirpath: str, names: list[str]) -> list[str]:
        skip = []
        for n in names:
            kind = special_kind(os.lstat(os.path.join(dirpath, n)).st_mode)
            if kind:
                skip.append(n)
                specials[str((Path(dirpath) / n).relative_to(s))] = "special:" + kind
        return skip

    shutil.copytree(s, d, symlinks=True, dirs_exist_ok=True, ignore=ignore)
    a, b = manifest(s), {**manifest(d), **specials}
    (d.parent / (d.name + ".sha256.json")).write_text(json.dumps(b, sort_keys=True))
    return {"ok": True, "verified": a == b, "files": len(a), "special": len(specials),
            "bytes": sum(p.lstat().st_size for p in d.rglob("*")
                         if p.is_file() and not p.is_symlink())}


def usage(d: str, max_files: int = USAGE_MAX_FILES) -> dict[str, object]:
    total, seen = 0, 0
    for dirpath, _dirs, files in os.walk(d):
        for name in files:
            seen += 1
            if seen > max_files:  # a bounded sample; the quota check treats it as a floor
                return {"ok": True, "bytes": total, "files": seen - 1, "truncated": True}
            st = os.lstat(os.path.join(dirpath, name))
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return {"ok": True, "bytes": total, "files": seen, "truncated": False}


def put(path: str) -> dict[str, object]:
    import base64

    data = base64.b64decode(os.environ["SELFMCP_PUT_B64"])
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o644)
    os.replace(tmp, p)
    return {"ok": True, "bytes": len(data)}


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[0] == "prep":
            res = prep(args[1], args[2], args[3], args[4:])
        elif args[0] == "copy-verify":
            res = copy_verify(args[1], args[2])
        elif args[0] == "usage":
            res = usage(args[1])
        elif args[0] == "put":
            res = put(args[1])
        else:
            raise ValueError("unknown command")
    except (IndexError, KeyError, ValueError, OSError) as exc:
        res = {"ok": False, "error": str(exc)[:300]}
    sys.stdout.write(json.dumps(res) + "\n")
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
