"""插件测试的 import 根：让 `apphub_notes_lib` 能被顶层 import。

插件包在 `plugins/<id>/py/` 下，不在工程 `src/` 里；pytest 的 `pythonpath`
只含 `src`，所以这里把 `py/` 加进 `sys.path`。生产环境由 `ModuleLoader`
按同样方式临时插入后加载；这个 conftest 放在 `tests/` 下，构建打包时整目录
被排除，不会带进插件成品。
"""

import sys
from pathlib import Path

_PY_ROOT = str(Path(__file__).resolve().parents[2])
if _PY_ROOT not in sys.path:
    sys.path.insert(0, _PY_ROOT)
