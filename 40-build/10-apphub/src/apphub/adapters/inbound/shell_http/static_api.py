"""插件静态资源：`GET /plugin-assets/{dir_name}/{file_path:path}`（计划 §4.10）。

安全边界（任何一条不满足都直接 HTTP 404，不回 envelope，别提内容）：
1. `dir_name` 必须是 `plugins_dir` 直属下一级，且 manifest 的 `id@version` 与它自洽；
2. 插件运行态必须是 `active`，或是「已启用未激活的纯 web 插件」（无 python 入口）；
   多版本共存时还必须对应当前活动版本，防止旧版本目录成为后门；
3. 读取范围限定在包内 `web/` 子树（`resolve` 后必须仍在 `web/` 内，防 `..` 与符号链接逃逸）；
4. 必须是常规文件，后缀只允许前端资源白名单；`.json/.py/.yaml/.toml` 一律拒绝；
5. 响应加 `nosniff`；SVG 加 CSP 禁脚本。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response

from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.shared.errors import AppError

# 后缀白名单：前端模块、样式、图片、字体与离线音视频足够；不开放任意 .json（防止 manifest/配置外泄）。
_ASSET_MEDIA_TYPES: dict[str, str] = {
    ".mjs": "text/javascript; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    # 插件随包携带的离线媒体资源（例如首页视频、音频）。
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".ogg": "video/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
}


def _not_found() -> JSONResponse:
    # 注意：不能抛 HTTPException(404)，因为壳的异常处理会把 404 转成 HTTP 200 envelope；
    # 静态资源契约要求真 404（前端 import 失败会走 PluginView 的占位逻辑）。
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def _coerce_dir(value: Any) -> Path | None:
    """把 runtime 上的目录值（str/Path/无参方法等）统一成 Path；取不到返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Path):
        return value
    if callable(value):
        try:
            value = value()
        except Exception:  # noqa: BLE001
            return None
        return _coerce_dir(value)
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001
        return None
    return Path(text) if text else None


def _resolve_plugins_dir(runtime: Any) -> Path | None:
    """从 runtime 上找 `data/plugins` 目录（契约未把该属性写死，按常见位置兜底）。"""
    for attr in ("plugins_dir", "plugins_root"):
        resolved = _coerce_dir(getattr(runtime, attr, None))
        if resolved is not None:
            return resolved
    host_paths = getattr(runtime, "host_paths", None)
    if isinstance(host_paths, dict):
        for key in ("plugins_dir", "plugins_root", "plugins", "data_plugins"):
            resolved = _coerce_dir(host_paths.get(key))
            if resolved is not None:
                return resolved
        data_dir = host_paths.get("data_dir") or host_paths.get("data_root") or host_paths.get("data")
        resolved_data = _coerce_dir(data_dir)
        if resolved_data is not None:
            return resolved_data / "plugins"
    installer = getattr(runtime, "installer", None)
    resolved_installer = _coerce_dir(getattr(installer, "plugins_dir", None) if installer is not None else None)
    if resolved_installer is not None:
        return resolved_installer
    getter = getattr(runtime, "plugins_dir_path", None)
    if callable(getter):
        try:
            resolved = _coerce_dir(getter())
        except Exception:  # noqa: BLE001
            resolved = None
        if resolved is not None:
            return resolved
    return None


def _plugin_state(runtime: Any, plugin_id: str) -> str:
    getter = getattr(runtime, "plugin_state", None)
    if callable(getter):
        try:
            return str(getter(plugin_id) or "")
        except Exception:  # noqa: BLE001 - 不存在/查询失败按不可服务处理
            return ""
    getter = getattr(runtime, "is_active", None)
    if callable(getter):
        try:
            return "active" if getter(plugin_id) else ""
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _plugin_info(runtime: Any, plugin_id: str) -> dict | None:
    getter = getattr(runtime, "get_plugin", None)
    if not callable(getter):
        return None
    try:
        info = getter(plugin_id)
    except Exception:  # noqa: BLE001
        return None
    return info if isinstance(info, dict) else None


def _safe_dir_name(dir_name: str) -> bool:
    """目录名只能是 `plugins_dir` 直属的单段名；禁止分隔符、隐藏目录与空串。"""
    if not dir_name or "/" in dir_name or "\\" in dir_name or "\x00" in dir_name:
        return False
    if dir_name in (".", "..") or dir_name.startswith("."):
        return False
    return True


def _safe_web_parts(file_path: str) -> list[str] | None:
    """把相对路径拆段并拒绝一切逃逸写法；合法返回路径段列表。"""
    text = str(file_path or "")
    if not text or "\x00" in text or "\\" in text:
        return None
    parts = text.split("/")
    for part in parts:
        if part in ("", ".", "..") or part.startswith("."):
            return None
    return parts


def _serve_asset(runtime: Any, dir_name: str, file_path: str) -> Response:
    if not _safe_dir_name(dir_name):
        return _not_found()
    plugins_dir = _resolve_plugins_dir(runtime)
    if plugins_dir is None:
        return _not_found()
    try:
        root = plugins_dir.resolve()
        pkg_dir = plugins_dir / dir_name
        # 先确认目录确实在 plugins_dir 直属下一级（防符号链接把 pkg_dir 指到外面）。
        if not pkg_dir.is_dir() or pkg_dir.resolve().parent != root:
            return _not_found()
    except (OSError, ValueError):
        return _not_found()

    # manifest 自洽校验：dir_name 必须等于 manifest 的 `<id>@<version>`。
    try:
        manifest = load_manifest_file(pkg_dir / "manifest.json", dir_name=dir_name, check_entry_files=False)
    except AppError:
        return _not_found()

    plugin_id = manifest.id
    state = _plugin_state(runtime, plugin_id)
    info = _plugin_info(runtime, plugin_id)
    if state != "active":
        # 仅放行「已启用但未激活的纯 web 插件」（on-demand 前端先渲染，再按需 ensure-active）。
        if state != "inactive" or manifest.python_entry:
            return _not_found()
        if isinstance(info, dict) and info.get("enabled") is False:
            return _not_found()
    if isinstance(info, dict):
        # 多版本共存时，只有当前活动版本可被访问，堵死旧版本目录后门。
        current_version = info.get("version")
        if current_version and str(current_version) != manifest.version:
            return _not_found()

    parts = _safe_web_parts(file_path)
    if parts is None:
        return _not_found()
    filename = parts[-1]
    suffix = Path(filename).suffix.lower()
    media_type = _ASSET_MEDIA_TYPES.get(suffix)
    if media_type is None:
        # 明示拒绝：.json/.py/.yaml/.toml 等不在白名单内（白名单天然覆盖，这里保留语义说明）。
        return _not_found()

    try:
        pkg_root = pkg_dir.resolve()
        web_root = (pkg_dir / "web").resolve()
        # 包内 web/ 自身也不能是指向包外的符号链接。
        web_root.relative_to(pkg_root)
        candidate = web_root.joinpath(*parts).resolve()
        # resolve 后必须仍在 web/ 内：挡住 `..` 与指向外部的符号链接。
        candidate.relative_to(web_root)
    except (OSError, ValueError):
        return _not_found()
    if not candidate.is_file():
        return _not_found()

    headers = {
        "X-Content-Type-Options": "nosniff",
        # 禁缓存：插件被禁用/卸载后浏览器不该还能从缓存里继续加载旧模块。
        "Cache-Control": "no-cache",
    }
    if suffix == ".svg":
        headers["Content-Security-Policy"] = "script-src 'none'; style-src 'unsafe-inline'"
    # FileResponse 流式发送并原生支持 Range/ETag/Last-Modified，音视频拖动不会整文件读入内存。
    return FileResponse(candidate, media_type=media_type, headers=headers)


def register_static_routes(app: FastAPI, *, runtime: Any) -> None:
    @app.get("/plugin-assets/{dir_name}/{file_path:path}")
    def get_plugin_asset(dir_name: str, file_path: str) -> Response:
        return _serve_asset(runtime, dir_name, file_path)

    # 兜底：像 `/plugin-assets/secret.txt` 这种被客户端规范化掉 `../` 后只剩一段的
    # 逃逸请求，若不接住会先落到 Starlette 的 redirect_slashes（307 到末尾加斜杠），
    # 再才 404。这里显式接住并直接 404，保证越界尝试永远是 404、不产生 307。
    @app.get("/plugin-assets")
    def get_plugin_asset_root() -> Response:
        return _not_found()

    @app.get("/plugin-assets/{rest:path}")
    def get_plugin_asset_fallback(rest: str) -> Response:  # noqa: ARG001 - 路径只用于兜底 404
        return _not_found()


__all__ = ["register_static_routes"]
