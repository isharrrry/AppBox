"""壳注入给插件的 `ctx.platform` 门面（§4.5 A 表第 5 项）。

只暴露 3 个基础设施函数：原生选择框、按命令解析图标、按本机路径读图片字节；
不暴露壳内部 store / supervisor。
"""

from __future__ import annotations

from apphub.adapters.outbound.exe_icon import icon_for_cmd, image_file_bytes
from apphub.adapters.outbound.file_picker import pick_path


class PlatformFacade:
    def pick_path(self, kind: str = "file"):
        return pick_path(kind)

    def icon_for_cmd(self, cmd: str, cwd: str = ""):
        return icon_for_cmd(cmd, cwd)

    def image_file_bytes(self, path: str):
        return image_file_bytes(path)


__all__ = ["PlatformFacade"]
