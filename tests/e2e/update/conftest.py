"""``make e2e-update`` drives real Docker; it runs only when the target sets the switch."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
