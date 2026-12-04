"""Shared fakes live in ``tests/wizard/wizard_fakes.py`` (no Docker, no network)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "wizard"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # wsmigrate_fakes
