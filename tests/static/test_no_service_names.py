"""F6 / ADR 0020 #1: core holds no service names.

Every service is a connector (ADR 0003); core code must not name one. This scans the core
directories for a deny list of service words. The only exemptions are data files that
are not behaviour, each with its reason; the test fails if an exempt file disappears, so
the list cannot rot.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "packages/server/src/selfmcp_server"

SCANNED = (
    SERVER / "tiering",
    SERVER / "catalog",
    SERVER / "gateway",
    SERVER / "mcp_front",
    ROOT / "packages/core/src/selfmcp_core/connectors",
    SERVER / "connectors",
    ROOT / "packages/installer/src",
)
MUST_EXIST = (*SCANNED[:4], SCANNED[6])  # the rest appear with WS-C1 / WS-C3

# ``mail_``/``tg_`` only at a word start, so ``email_address`` is not a hit.
DENY = re.compile(r"telegram|(?<![a-z0-9])tg_|(?<![a-z0-9])mail_|imap|smtp", re.IGNORECASE)

EXEMPT = {
    # Search vocabulary: what people type ("telegram", "почта") mapped to concepts. Words
    # a user may say, not code that treats a service specially.
    SERVER / "catalog/synonyms.yaml": "search vocabulary",
    # Synthetic 300-tool catalog for tests and the eval fixture (golden search pins).
    SERVER / "catalog/fixtures.py": "synthetic test catalog",
}
TEXT_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".toml", ".md", ".txt", ".html", ".j2",
                 ".sql", ".cfg", ".ini", ".sh", ".ps1", ""}


def _files() -> list[Path]:
    out: list[Path] = []
    for base in SCANNED:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix in TEXT_SUFFIXES:
                out.append(p)
    return out


def hits(text: str) -> list[str]:
    return [m.group(0) for m in DENY.finditer(text)]


def test_scanned_dirs_exist() -> None:
    missing = [str(p.relative_to(ROOT)) for p in MUST_EXIST if not p.is_dir()]
    assert not missing, f"scan roots moved: {missing} (update SCANNED)"


def test_exempt_files_exist() -> None:
    missing = [str(p.relative_to(ROOT)) for p in EXEMPT if not p.is_file()]
    assert not missing, f"stale exemptions: {missing}"


@pytest.mark.parametrize("sample", ["COLD_START = ('tg_search',)", "mail_search",
                                    "Telegram", "aiosmtplib", "IMAP4_SSL"])
def test_deny_list_catches(sample: str) -> None:
    assert hits(sample)


@pytest.mark.parametrize("sample", ["email_address", "setting_x", "bitmap", "notes_search"])
def test_deny_list_ignores(sample: str) -> None:
    assert not hits(sample)


def test_no_service_names_in_core() -> None:
    found = []
    for p in _files():
        if p in EXEMPT:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if hits(line):
                found.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:120]}")
    assert not found, "service names in core:\n" + "\n".join(found)
