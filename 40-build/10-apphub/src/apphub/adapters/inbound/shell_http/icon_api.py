"""壳只读路由：`GET /api/icon`（按本机路径读一张图片）。

它**不是通用文件读取器**：只认图片扩展名、必须是常规文件、且不超过 2 MB，
闸门在组合根注入的 `image_file_bytes`（见 outbound/exe_icon.py）。
这里再叠一层响应头：禁浏览器猜类型；SVG 直接打开时不许跑脚本。
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI
from fastapi.responses import Response

from apphub.application.shared.errors import CODE_NOT_FOUND, AppError

# 与 outbound/exe_icon.py 的 MAX_ICON_BYTES 同口径：注入的读取函数即便放宽，
# 入站层也不把超大文件整段塞回浏览器（每次请求都要过一遍网络）。
MAX_ICON_BYTES = 2 * 1024 * 1024


def register_icon_routes(
    app: FastAPI,
    *,
    image_file_bytes: Callable[[str], tuple[bytes, str] | None] | None = None,
) -> None:
    @app.get("/api/icon")
    def local_icon(path: str = "") -> Response:
        found: Any = image_file_bytes(path) if image_file_bytes is not None else None
        if found is None:
            raise AppError(CODE_NOT_FOUND, f"读不到这个图标文件：{path}", field="path")
        payload, media_type = found
        # 只读图片：非图片 MIME 或超过 2 MB 一律按「读不到」处理，不新增文件读取面。
        if not isinstance(media_type, str) or not media_type.startswith("image/"):
            raise AppError(CODE_NOT_FOUND, f"读不到这个图标文件：{path}", field="path")
        if not isinstance(payload, (bytes, bytearray)) or len(payload) > MAX_ICON_BYTES:
            raise AppError(CODE_NOT_FOUND, f"读不到这个图标文件：{path}", field="path")
        headers = {
            "Cache-Control": "private, max-age=300",
            # 不让浏览器猜类型：一个 `.png` 里塞 HTML 就变成了同源页面。
            "X-Content-Type-Options": "nosniff",
        }
        if media_type == "image/svg+xml":
            # SVG 能带脚本。走 <img> 时不执行，但直接访问 URL 会在同源下跑起来。
            headers["Content-Security-Policy"] = "script-src 'none'; style-src 'unsafe-inline'"
        return Response(content=payload, media_type=media_type, headers=headers)


__all__ = ["MAX_ICON_BYTES", "register_icon_routes"]
