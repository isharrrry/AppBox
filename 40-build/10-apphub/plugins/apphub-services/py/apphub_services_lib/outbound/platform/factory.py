"""平台选择：用例层不 import 本包，由组合根决定注入哪一个。"""

import sys

from .windows import WindowsPlatform
from .linux import UnixPlatform

PlatformImpl = WindowsPlatform | UnixPlatform


def make_platform(name: str | None = None) -> PlatformImpl:
    """按平台名造实现；缺省用 `sys.platform`。

    Windows 与其余（Linux/macOS）是当前两套；将来接 RT Linux 交叉验证机时，
    若它的进程/端口语义与 Linux 一致，直接复用 UnixPlatform 即可。
    """
    actual = (name or sys.platform).lower()
    if actual.startswith("win"):
        return WindowsPlatform()
    return UnixPlatform()
