"""Synthetic homes: copy ``tests/fixtures/home/<os>/`` into a temp folder, fill in the
runtime values and generate the images (ARCH §17.2, ADR 0061).

Templates in the tree:
- ``{{home}}`` / ``{{onedrive}}``: the materialized home / OneDrive folder;
- ``{{planted:<id>}}``: a secret-shaped value of the kind ``expected.yaml`` names;
- ``{{bait:<id>}}``: a random-looking non-secret value.
In ``.json`` and ``.toml`` files values are escaped as JSON string content (valid in TOML
basic strings), so Windows-style paths stay valid.

Every planted and bait id must be declared in ``expected.yaml`` and used in the tree;
anything else is an error, so the fixture and its ground truth cannot drift apart.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from selfmcp_installer.contracts.types import OS_NAMES, OsName
from selfmcp_installer.paths.tables import fixture_env
from selfmcp_installer.testing import planted as P

EXPECTED = "expected.yaml"
FIXTURE_SCHEMA = "selfmcp.home-fixture/v1"
_TOKEN = re.compile(r"\{\{(home|onedrive|planted:[a-z0-9_]+|bait:[a-z0-9_]+)\}\}")
_TEXT_EXT = frozenset({".md", ".json", ".toml", ".jsonl", ".log", ".canvas", ".txt",
                       ".yaml", ".yml"})


class FixtureError(ValueError):
    pass


def fixtures_root() -> Path:
    """``$SELFMCP_HOME_FIXTURES`` or ``tests/fixtures/home`` of this checkout."""
    env = os.environ.get("SELFMCP_HOME_FIXTURES")
    if env:
        return Path(env)
    for parent in Path(__file__).resolve().parents:
        cand = parent / "tests" / "fixtures" / "home"
        if (cand / "macos" / EXPECTED).is_file():
            return cand
    raise FixtureError("tests/fixtures/home not found; set SELFMCP_HOME_FIXTURES")


def load_expected(os_name: OsName, root: Path | None = None) -> dict[str, Any]:
    path = (root or fixtures_root()) / os_name / EXPECTED
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != FIXTURE_SCHEMA \
            or data.get("os") != os_name:
        raise FixtureError(f"{path}: not a {os_name} home fixture")
    return data


@dataclass
class HomeFixture:
    os: OsName
    root: Path  # the materialized copy of tests/fixtures/home/<os>/
    expected: Mapping[str, Any]
    values: dict[str, str] = field(default_factory=dict, repr=False)  # planted id -> value
    bait: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def home(self) -> Path:
        return self.root / str(self.expected["home"])

    @property
    def onedrive(self) -> Path | None:
        od = self.expected.get("onedrive")
        return None if not od else self.root / od

    @property
    def env(self) -> dict[str, str]:
        return fixture_env(self.os, self.home, onedrive=self.onedrive)

    def path(self, rel: str) -> Path:
        """A path from ``expected.yaml`` (relative to the fixture folder)."""
        return self.root.joinpath(*rel.split("/"))

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def is_placeholder(self, path: Path) -> bool:
        """Stand-in for the OneDrive "not on disk" attribute (a scanner hook in tests)."""
        return self.rel(path) in set(self.expected.get("cloud_placeholders") or ())

    def planted(self, expect: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.expected["planted"])
        return [p for p in rows if expect is None or p["expect"] == expect]

    def truth(self) -> list[tuple[str, str]]:
        """``(file, value)`` pairs the filter must find (``expect: detect``)."""
        return sorted((f, self.values[p["id"]]) for p in self.planted("detect")
                      for f in p["files"])


def _escape(value: str, suffix: str) -> str:
    if suffix in (".json", ".toml", ".canvas", ".jsonl"):
        return json.dumps(value, ensure_ascii=False)[1:-1]
    return value


def materialize(os_name: OsName, dest: Path, *, seed: str = "selfmcp-fixtures",
                root: Path | None = None, images: bool = True) -> HomeFixture:
    """Copy the fixture into ``dest`` (created; must not exist or be empty) and fill it."""
    if os_name not in OS_NAMES:
        raise FixtureError(f"unknown os {os_name!r}")
    src = (root or fixtures_root()) / os_name
    expected = load_expected(os_name, root)
    if dest.exists() and any(dest.iterdir()):
        raise FixtureError(f"{dest} is not empty")
    shutil.copytree(src, dest, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(EXPECTED, "__pycache__", ".DS_Store"))
    fx = HomeFixture(os_name, dest, expected)
    kinds = {p["id"]: p["kind"] for p in expected["planted"]}
    bait_kinds = {b["id"]: b["kind"] for b in expected.get("bait") or ()}
    fx.values = {pid: P.planted_value(kind, pid, seed) for pid, kind in kinds.items()}
    fx.bait = {bid: P.bait_value(kind, bid, seed) for bid, kind in bait_kinds.items()}
    seen: set[str] = set()
    home = str(fx.home)
    onedrive = str(fx.onedrive) if fx.onedrive else None
    for path in sorted(p for p in dest.rglob("*") if p.is_file()):
        if path.suffix.lower() not in _TEXT_EXT:
            continue
        text = path.read_text(encoding="utf-8")

        def sub(m: re.Match[str], path: Path = path) -> str:
            tok = m.group(1)
            seen.add(tok)
            if tok == "home":
                v = home
            elif tok == "onedrive":
                if onedrive is None:
                    raise FixtureError(f"{path}: {{{{onedrive}}}} in a fixture without one")
                v = onedrive
            else:
                kind, _, ident = tok.partition(":")
                table = fx.values if kind == "planted" else fx.bait
                if ident not in table:
                    raise FixtureError(f"{path}: {tok} is not declared in {EXPECTED}")
                v = table[ident]
            return _escape(v, path.suffix.lower())

        new = _TOKEN.sub(sub, text)
        if re.search(r"\{\{[a-z:_0-9]+\}\}", new):
            raise FixtureError(f"{path}: unknown template token left")
        if new != text:
            path.write_text(new, encoding="utf-8", newline="\n")
    unused = ({f"planted:{i}" for i in kinds} | {f"bait:{i}" for i in bait_kinds}) - seen
    if unused:
        raise FixtureError(f"declared in {EXPECTED} but not used in the tree: "
                           f"{sorted(unused)}")
    if images:
        from selfmcp_installer.testing.images import generate

        for img in expected.get("images") or ():
            generate(img["generator"], fx.path(img["file"]), seed=f"{seed}:{img['file']}")
    return fx
