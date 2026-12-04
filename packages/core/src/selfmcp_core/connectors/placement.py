"""Where an MCP found in a client config should run (ADR 0083, ADR 0085).

Some MCPs drive the owner's own computer (a browser with the owner's profile, desktop
apps, AppleScript, computer use) and cannot work from a server. ``advise`` scores an entry
against **data** (``catalog/local-only/signals.yaml``): package name parts, options in the
arguments and words in the descriptions. At the threshold the default is "keep on this
computer" (``device``); below it "move to the server". The owner can override either way
unless the entry cannot run on a server at all (``movable`` is false: local paths, own
scripts, a server on this computer's loopback).

This module holds no package names: the words and the known local-only manifests
(``placement: device``) live in the catalog folder and reach inference through
``InferCatalog.signals`` / ``InferCatalog.local_only`` (``load_local_only``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from selfmcp_core.connectors.manifest import Manifest, parse_manifest
from selfmcp_core.contracts.types import Placement

SIGNALS_SCHEMA = "selfmcp.placement-signals/v1"
SIGNALS_FILE = "signals.yaml"
_PARTS = re.compile(r"[/@._-]+")
_WORD = re.compile(r"^[a-z0-9][a-z0-9 -]{0,39}$")
_OPTION = re.compile(r"^--?[a-z][a-z0-9-]{0,40}$")
MAX_WEIGHT = 5


class SignalsInvalid(ValueError):
    pass


@dataclass(frozen=True)
class DeviceSignals:
    """The scoring data (``signals.yaml``). Weights are small integers."""

    name_parts: Mapping[str, int] = field(default_factory=dict)
    device_options: Mapping[str, int] = field(default_factory=dict)
    server_options: Mapping[str, int] = field(default_factory=dict)
    description_words: Mapping[str, int] = field(default_factory=dict)
    # name parts of packages that also run headless; ``server_options`` count only for
    # them (or for a name with no hit at all), never for desktop or OS automation
    headless_parts: frozenset[str] = frozenset()
    description_cap: int = 1  # below ``threshold``: a description only confirms a signal
    threshold: int = 2


NO_SIGNALS = DeviceSignals()


@dataclass(frozen=True)
class PlacementAdvice:
    """The default for one entry and why. ``reasons`` are short plain phrases built from
    our own vocabulary (never from the entry's values), safe to show and to log."""

    default: Placement
    movable: bool = True  # False: it cannot run on the server at all
    score: int = 0
    reasons: tuple[str, ...] = ()

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    def public(self) -> dict[str, Any]:
        return {"default": self.default, "movable": self.movable, "score": self.score,
                "reasons": list(self.reasons)}


def fixed_device(reason: str) -> PlacementAdvice:
    """Cannot run on the server (local paths, own script, loopback server)."""
    return PlacementAdvice("device", movable=False, score=0, reasons=(reason,))


def catalog_device(title: str) -> PlacementAdvice:
    return PlacementAdvice("device", movable=False, score=0,
                           reasons=(f"the catalog lists {title} as a tool of this computer",))


SERVER_PLAIN = PlacementAdvice("server", reasons=("nothing in it needs this computer",))


# ------------------------------------------------------------------ loading

def _weights(raw: Any, what: str, key_re: re.Pattern[str]) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SignalsInvalid(f"{what} must be a mapping")
    out: dict[str, int] = {}
    for k, v in raw.items():
        k = str(k).strip().lower()
        if not key_re.match(k):
            raise SignalsInvalid(f"{what}: bad key {k!r}")
        if isinstance(v, bool) or not isinstance(v, int) or not 0 < v <= MAX_WEIGHT:
            raise SignalsInvalid(f"{what}.{k}: weight must be 1..{MAX_WEIGHT}")
        out[k] = v
    return out


def parse_signals(text: str) -> DeviceSignals:
    data = yaml.safe_load(text)
    if not isinstance(data, Mapping) or data.get("schema") != SIGNALS_SCHEMA:
        raise SignalsInvalid(f"not a {SIGNALS_SCHEMA} document")
    threshold, cap = data.get("threshold", 2), data.get("description_cap", 1)
    for name, v in (("threshold", threshold), ("description_cap", cap)):
        if isinstance(v, bool) or not isinstance(v, int) or not 0 < v <= 20:
            raise SignalsInvalid(f"{name} must be 1..20")
    if cap >= threshold:
        raise SignalsInvalid("description_cap must be below threshold (a description "
                             "alone never keeps an entry on the computer)")
    name_parts = _weights(data.get("name_parts"), "name_parts", _WORD)
    raw_headless = data.get("headless_parts") or []
    if not isinstance(raw_headless, list):
        raise SignalsInvalid("headless_parts must be a list")
    headless = frozenset(str(w).strip().lower() for w in raw_headless)
    if not headless <= set(name_parts):
        raise SignalsInvalid("headless_parts must be keys of name_parts")
    return DeviceSignals(
        name_parts=name_parts, headless_parts=headless,
        device_options=_weights(data.get("device_options"), "device_options", _OPTION),
        server_options=_weights(data.get("server_options"), "server_options", _OPTION),
        description_words=_weights(data.get("description_words"), "description_words",
                                   _WORD),
        description_cap=cap, threshold=threshold)


def load_local_only(folder: Path | None) -> tuple[tuple[Manifest, ...], DeviceSignals | None]:
    """``catalog/local-only``: known local-only manifests (each must say
    ``placement: device``) and ``signals.yaml``. A missing folder gives nothing."""
    if folder is None or not folder.is_dir():
        return (), None
    manifests: list[Manifest] = []
    for p in sorted(folder.glob("*.yaml")):
        if p.name == SIGNALS_FILE:
            continue
        m = parse_manifest(p.read_text(encoding="utf-8"))
        if m.placement != "device":
            raise SignalsInvalid(f"{p.name}: a local-only entry must say placement: device")
        manifests.append(m)
    sig = folder / SIGNALS_FILE
    return tuple(manifests), (parse_signals(sig.read_text(encoding="utf-8"))
                              if sig.is_file() else None)


# ------------------------------------------------------------------ scoring

def _name_hits(ident: str, words: Iterable[str]) -> list[str]:
    parts = [p for p in _PARTS.split(ident.lower()) if p]
    joined = "-" + "-".join(parts) + "-"
    return [w for w in words if f"-{'-'.join(_PARTS.split(w))}-" in joined]


def _options(args: Sequence[str]) -> set[str]:
    return {a.partition("=")[0].lower() for a in args if a.startswith("-")}


def _description_hits(texts: Iterable[str], words: Iterable[str]) -> list[str]:
    blob = " ".join(t.lower() for t in texts if isinstance(t, str))[:20000]
    return [w for w in words if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", blob)]


def advise(signals: DeviceSignals | None, ident: str, args: Sequence[str] = (),
           descriptions: Iterable[str] = ()) -> PlacementAdvice:
    """Score one package entry. ``ident`` is the package name, ``args`` the arguments
    after it, ``descriptions`` the package and tool descriptions known offline."""
    s = signals or NO_SIGNALS
    score, reasons = 0, []
    names = _name_hits(ident, s.name_parts)
    if names:
        score += max(s.name_parts[w] for w in names)
        reasons.append("its name says it drives " + _what(names))
    opts = _options(args)
    dev = sorted(o for o in opts if o in s.device_options)
    if dev:
        score += sum(s.device_options[o] for o in dev)
        reasons.append("it uses this computer's browser or app (" + ", ".join(dev) + ")")
    srv = sorted(o for o in opts if o in s.server_options)
    if names and not any(w in s.headless_parts for w in names):
        srv = []  # desktop / OS automation: "--headless" does not take it off the screen
    if srv:
        score -= sum(s.server_options[o] for o in srv)
        reasons.append("it can run without a screen (" + ", ".join(srv) + ")")
    words = _description_hits(descriptions, s.description_words)
    if words:
        score += min(s.description_cap, sum(s.description_words[w] for w in words))
        reasons.append("its description mentions " + ", ".join(sorted(words)[:4]))
    if score >= s.threshold:
        return PlacementAdvice("device", movable=True, score=score, reasons=tuple(reasons))
    return PlacementAdvice("server", movable=True, score=score,
                           reasons=tuple(reasons) or SERVER_PLAIN.reasons)


def _what(names: Sequence[str]) -> str:
    return "a browser, app or the desktop of this computer (" + ", ".join(sorted(names)) + ")"
