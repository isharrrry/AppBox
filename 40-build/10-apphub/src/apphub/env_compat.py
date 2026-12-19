"""环境变量取名兼容：`APPHUB_*` 优先，未设置时回退旧的 `DEPLOYHUB_*`。

改名后部署机上仍可能留着旧变量或旧启动脚本，因此读取侧必须同时认两套；
两套同时存在时以新变量为准（与“配置项同名时新入口优先”的迁移口径一致）。
"""

from __future__ import annotations

import os

_PREFIXES = ("APPHUB_", "DEPLOYHUB_")


def env_name(suffix: str) -> str:
    """返回首选规范变量名，例如 `env_name("TOKEN") -> "APPHUB_TOKEN"`。"""
    return f"APPHUB_{suffix}"


def get_env(suffix: str, default: str = "") -> str:
    """按 `APPHUB_*` > `DEPLOYHUB_*` > default 的优先级读取环境变量。"""
    for prefix in _PREFIXES:
        value = os.environ.get(f"{prefix}{suffix}")
        if value is not None:
            return value
    return default


def has_env(suffix: str) -> bool:
    """任意一套前缀设置了都算有。"""
    return any(f"{prefix}{suffix}" in os.environ for prefix in _PREFIXES)
