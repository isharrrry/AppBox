"""组合根兼容入口：壳只装配内核与插件运行时，不再 import 任何业务域。

插件化完成后，真正的装配逻辑在 `apphub.host.shell_app`；这里保留 `build_runtime` /
`build_app` / `Runtime` 这几个历史名字，方便既有脚本与测试平滑迁移。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from apphub.env_compat import get_env
from apphub.host.shell_app import (
    DEFAULT_WEB_DIST,
    ENV_WEB_DIST,
    ShellRuntime,
    build_shell_app,
    build_shell_runtime,
)

Runtime = ShellRuntime


def build_runtime(**kwargs) -> ShellRuntime:
    """兼容旧名：等价于 `build_shell_runtime`。"""
    return build_shell_runtime(**kwargs)


def build_app(*, settings=None, **kwargs) -> FastAPI:
    """只要 FastAPI 应用时的便捷入口。"""
    return build_shell_app(settings=settings, **kwargs)


def mount_web_dist(app: FastAPI, dist: Path | None = None) -> bool:
    """把 `web/dist` 挂到 `/`（已挂壳路由的应用才能调用；必须最后挂）。"""
    directory = Path(get_env("WEB_DIST", "") or (dist or DEFAULT_WEB_DIST))
    if not (directory / "index.html").is_file():
        return False
    app.mount("/", StaticFiles(directory=str(directory), html=True), name="web")
    return True


__all__ = [
    "Runtime",
    "ShellRuntime",
    "build_runtime",
    "build_app",
    "build_shell_runtime",
    "build_shell_app",
    "mount_web_dist",
    "DEFAULT_WEB_DIST",
    "ENV_WEB_DIST",
]
