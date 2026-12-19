"""同上：单独跑 `tests/` 目录时也能把 `py/` 加进 `sys.path`。"""

import sys
from pathlib import Path

_PY_ROOT = str(Path(__file__).resolve().parents[2])
if _PY_ROOT not in sys.path:
    sys.path.insert(0, _PY_ROOT)
