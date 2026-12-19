"""平台选择：用例层不 import 本包，由组合根决定注入哪一个。

注意：Windows 实现依赖 `ctypes.WINFUNCTYPE` 等 Windows 专属符号，
不能在 Linux 上被提前 import（否则插件在 Linux 启动就会报 AttributeError）。
因此按平台延迟导入，类型标注只在 TYPE_CHECKING 下引用两个实现。
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .linux import UnixPlatform
    from .windows import WindowsPlatform

    PlatformImpl = WindowsPlatform | UnixPlatform


def make_platform(name: str | None = None) -> "PlatformImpl":
    """按平台名造实现；缺省用 `sys.platform`。

    Windows 与其余（Linux/macOS）是当前两套；将来接 RT Linux 交叉验证机时，
    若它的进程/端口语义与 Linux 一致，直接复用 UnixPlatform 即可。
    """
    actual = (name or sys.platform).lower()
    if actual.startswith("win"):
        from .windows import WindowsPlatform

        return WindowsPlatform()
    from .linux import UnixPlatform

    return UnixPlatform()
