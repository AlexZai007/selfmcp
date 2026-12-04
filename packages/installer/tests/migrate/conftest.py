"""WS-Migrate/Trash/Device tests: shared fakes live in ``tests/wsmigrate_fakes.py``."""

import sys
from pathlib import Path

_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)
