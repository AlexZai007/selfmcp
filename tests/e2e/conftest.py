"""e2e tests drive real Docker; they run only when their make target sets the switch."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fake_vps"))
