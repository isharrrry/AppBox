"""平台实现：Windows 与 Unix 两套，由 factory 按 `sys.platform` 选。"""

from .factory import make_platform

__all__ = ["make_platform"]
