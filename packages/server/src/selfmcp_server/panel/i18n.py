"""Panel strings: one English table (``strings/en.toml``) behind one ``t()`` helper
(ARCH §1.1, REQ 6). No template or route carries user-visible text of its own."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

STRINGS_DIR = Path(__file__).parent / "strings"


class MissingString(KeyError):
    """A key that is not in the table: a bug, never shown as a silent fallback."""


def _flatten(table: Mapping[str, Any], prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in table.items():
        name = f"{prefix}{key}"
        if isinstance(value, Mapping):
            out.update(_flatten(value, name + "."))
        elif isinstance(value, str):
            out[name] = value
        else:
            raise ValueError(f"string {name!r} must be text")
    return out


class Strings:
    def __init__(self, table: Mapping[str, Any], lang: str = "en") -> None:
        self.lang = lang
        self.flat = _flatten(table)

    def has(self, key: str) -> bool:
        return key in self.flat

    def t(self, key: str, /, **values: Any) -> str:
        try:
            text = self.flat[key]
        except KeyError:
            raise MissingString(key) from None
        return text.format(**values) if values else text

    def tn(self, key: str, n: int, /, **values: Any) -> str:
        """Plural: ``<key>.one`` for 1, ``<key>.other`` otherwise; ``{n}`` is the count."""
        return self.t(f"{key}.{'one' if n == 1 else 'other'}", n=n, **values)

    def label(self, group: str, value: object) -> str:
        """Display name of an enum-like value (state, trust, status); unknown values of an
        open set fall back to ``<group>.unknown``."""
        key = f"{group}.{value}"
        return self.flat[key] if key in self.flat else self.t(f"{group}.unknown")


@lru_cache(maxsize=4)
def load_strings(lang: str = "en") -> Strings:
    with (STRINGS_DIR / f"{lang}.toml").open("rb") as fh:
        return Strings(tomllib.load(fh), lang)
