"""Dependency licence gate (ARCH R17). Fails on licences incompatible with AGPL-3.0-only
or non-free terms. Run: ``uv run python tools/check_licenses.py``."""

from __future__ import annotations

import json
import re
import subprocess
import sys

DENY = re.compile(
    r"SSPL|Server Side Public|BUSL|Business Source|Commons Clause|Proprietary|"
    r"Non-?Commercial|CC-BY-NC|Elastic License|GPL-2\.0-only|GPLv2 only",
    re.IGNORECASE,
)
OWN = re.compile(r"^selfmcp(-|$)")


def main() -> int:
    out = subprocess.run(
        [sys.executable, "-m", "piplicenses", "--format=json", "--from=mixed"],
        check=True, capture_output=True, text=True,
    ).stdout
    bad, unknown = [], []
    for pkg in json.loads(out):
        name, lic = pkg["Name"], pkg["License"]
        if OWN.match(name.lower()):
            continue
        if DENY.search(lic):
            bad.append(f"{name} {pkg['Version']}: {lic}")
        elif lic.strip().upper() in ("UNKNOWN", ""):
            unknown.append(name)
    for line in bad:
        print(f"DENIED  {line}")
    if unknown:
        print(f"note: licence metadata missing for: {', '.join(sorted(unknown))}")
    print(f"licence gate: {'FAIL' if bad else 'ok'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
