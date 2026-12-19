"""旧命令兼容入口：`python -m deployhub.host.main` 转发到 apphub。

仅作过渡期旧启动脚本/文档命令转发，不带业务逻辑；新入口是 `python -m apphub.host.main`。
"""

import warnings

from apphub.host.main import main

warnings.warn(
    "python -m deployhub.host.main 已更名为 python -m apphub.host.main，旧入口将在过渡期后移除",
    DeprecationWarning,
    stacklevel=2,
)

if __name__ == "__main__":
    main()
