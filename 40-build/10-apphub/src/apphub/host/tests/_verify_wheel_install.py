"""兼容旧入口：发布前 wheel / CLI / 首页验证统一由 `tools/verify_release.py` 执行。

保留本文件是为了让原有验证命令继续可用：
    python src/apphub/host/tests/_verify_wheel_install.py
"""

from __future__ import annotations

import runpy
from pathlib import Path


def main() -> int:
    script = Path(__file__).resolve().parents[4] / "tools" / "verify_release.py"
    if not script.is_file():
        raise SystemExit(f"找不到发布验证脚本：{script}")
    raise SystemExit(runpy.run_path(str(script), run_name="__main__") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
