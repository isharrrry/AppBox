"""插件化壳的入站 HTTP 组合入口。

- 鉴权守卫：设了访问令牌后，除 `/api/auth/status|login` 外所有 `/api/*` 先过门；
  只放行兼容头 `X-AppHub-Token` / `X-DeployHub-Token` 与 `?token=`，两头冲突一律拒绝；
- CORS 只放行 Vite dev 的 5101，避免任意网页跨域操作本机进程；
- 四个异常 handler 把校验失败/HTTP 异常/业务异常统一转成 envelope；
  未捕获异常才回 HTTP 500 + `CODE_INTERNAL`；
- 所有壳 API 与后续槽位路由都排在 `StaticFiles` 根挂载之前，避免 SPA 兜底吃掉接口。
"""

from __future__ import annotations

import hmac
import inspect
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.adapters.inbound.shell_http.capabilities_api import register_capabilities_routes
from apphub.adapters.inbound.shell_http.envelope import envelope
from apphub.adapters.inbound.shell_http.events_api import register_events_routes
from apphub.adapters.inbound.shell_http.health_api import register_health_routes
from apphub.adapters.inbound.shell_http.icon_api import register_icon_routes
from apphub.adapters.inbound.shell_http.plugins_api import register_plugins_routes
from apphub.adapters.inbound.shell_http.settings_api import register_settings_routes
from apphub.adapters.inbound.shell_http.static_api import register_static_routes
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_UNAUTHORIZED,
    AppError,
)

logger = logging.getLogger("apphub.http")

# 鉴权放行的两个端点：status 决定要不要显示登录遮罩，login 是唯一能验证令牌的地方。
# 其余 `/api/*`（包括 health）在设了令牌后一律先过门。
PUBLIC_API_PATHS = frozenset({"/api/auth/status", "/api/auth/login"})


def _install_auth_guard(app: FastAPI, console_settings: Any) -> None:
    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        """中间件比逐路由挂依赖可靠：新加端点不会因为忘了挂而裸奔。"""
        if console_settings is None or not console_settings.enabled:
            return await call_next(request)
        path = request.url.path
        if not path.startswith("/api/") or path in PUBLIC_API_PATHS:
            return await call_next(request)
        if request.method == "OPTIONS":
            return await call_next(request)
        new_header = request.headers.get("X-AppHub-Token") or ""
        old_header = request.headers.get("X-DeployHub-Token") or ""
        if new_header and old_header and not hmac.compare_digest(new_header, old_header):
            return JSONResponse(
                envelope(
                    CODE_UNAUTHORIZED,
                    "请求头令牌冲突：X-AppHub-Token 与 X-DeployHub-Token 不一致",
                    data={"token_required": True},
                )
            )
        presented = new_header or old_header or request.query_params.get("token") or ""
        if not console_settings.verify(presented):
            return JSONResponse(
                envelope(
                    CODE_UNAUTHORIZED,
                    "未授权：缺少或错误的访问令牌",
                    data={"token_required": True},
                )
            )
        return await call_next(request)


def _install_cors(app: FastAPI) -> None:
    # 同源部署根本不需要 CORS；只放行 Vite dev 的 5101，避免任意网页跨域起停本机进程。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5101", "http://localhost:5101"],
        # PATCH 是插件管理（pinned/route_overrides）需要的。
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=[
            "Content-Type",
            "X-AppHub-Token",
            "X-DeployHub-Token",
            # 插件安装走原始 body + X-Filename，跨域 dev 时需要放行。
            "X-Filename",
        ],
    )


def _install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def on_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        """参数不合法也走 envelope：前端只认 `code`，422 + detail 会打穿错误分支。"""
        errors = exc.errors()
        first = errors[0] if errors else {}
        where = ".".join(str(part) for part in first.get("loc", ())) or "body"
        return JSONResponse(
            envelope(
                CODE_BAD_REQUEST,
                f"请求参数不合法（{where}）：{first.get('msg', '')}",
            )
        )

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # 404 用 6001；405 等其余 HTTP 语义错误统一回 6010，HTTP 状态仍为 200。
        code = CODE_NOT_FOUND if exc.status_code == 404 else CODE_BAD_REQUEST
        return JSONResponse(
            envelope(code, f"HTTP {exc.status_code}：{exc.detail}"),
            status_code=200,
        )

    @app.exception_handler(AppError)
    async def on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(Exception)
    async def on_unexpected(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("未捕获异常", exc_info=exc)
        return JSONResponse(
            envelope(CODE_INTERNAL, "服务内部错误，详见服务端日志"),
            status_code=500,
        )


def mount_shell_routes(
    app: FastAPI,
    *,
    console_settings: Any,
    runtime: Any,
    console_facade: Any = None,
    icon_for_cmd: Any = None,  # noqa: ARG001 - 保留装配签名，供后续插件/壳路由取用
    image_file_bytes: Any = None,
    started_at: float | None = None,
) -> None:
    """把壳普通路由、管理 API、能力调用与插件静态资源注册到既有 app。

    单独抽出来是为了让组合根或测试可以复用同一套路由装配；中间件/异常 handler
    由 `create_shell_app` 安装（对已启动的 app 不能重复 add_middleware）。
    """
    actual_started = time.time() if started_at is None else started_at
    register_settings_routes(app, console_settings=console_settings, console_facade=console_facade)
    register_health_routes(app, runtime=runtime, started_at=actual_started)
    register_icon_routes(app, image_file_bytes=image_file_bytes)
    register_events_routes(app, runtime=runtime)
    register_plugins_routes(app, runtime=runtime)
    register_capabilities_routes(app, runtime=runtime)
    register_static_routes(app, runtime=runtime)


def create_shell_app(
    *,
    console_settings: Any,
    runtime: Any,
    console_facade: Any = None,
    platform_facade: Any = None,
    icon_for_cmd: Any = None,
    image_file_bytes: Any = None,
    on_startup: Any = None,
    on_shutdown: Any = None,
    version: str = "0.2.0",
    web_dist: str | Path | None = None,
    mount_static: bool = True,
) -> FastAPI:
    """创建插件化壳的 FastAPI 应用。

    runtime 全程 duck-type 使用（不 import host/plugin_runtime），方便内核单测与
    并行开发时注入 fake。组合根若还要挂槽位路由，请在静态挂载前调用
    `mount_slot_routes(app, registry=..., runtime=...)`；即使后调用，槽位挂载函数
    也会自动插到根 StaticFiles 之前。
    """
    started_at = time.time()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if on_startup is not None:
            result = on_startup()
            if inspect.isawaitable(result):
                await result
        try:
            yield
        finally:
            if on_shutdown is not None:
                result = on_shutdown()
                if inspect.isawaitable(result):
                    await result

    app = FastAPI(title="apphub 部署中枢", version=version, lifespan=lifespan)
    # 供插件/调试读取的装配句柄；不影响函数式端点。
    app.state.console_settings = console_settings
    app.state.runtime = runtime
    app.state.console_facade = console_facade
    app.state.platform_facade = platform_facade
    app.state.icon_for_cmd = icon_for_cmd
    app.state.image_file_bytes = image_file_bytes

    _install_auth_guard(app, console_settings)
    _install_cors(app)
    _install_exception_handlers(app)
    mount_shell_routes(
        app,
        console_settings=console_settings,
        runtime=runtime,
        console_facade=console_facade,
        icon_for_cmd=icon_for_cmd,
        image_file_bytes=image_file_bytes,
        started_at=started_at,
    )

    # 根静态挂载必须是最后一条路由：它是 SPA 兜底，先挂会把 /api/* 全吃掉。
    if mount_static and web_dist is not None:
        directory = Path(web_dist)
        if directory.is_dir():
            app.mount("/", StaticFiles(directory=str(directory), html=True), name="web")
        else:
            logger.info("未挂载前端产物：%s 目录不存在（只提供 API）", directory)
    return app


__all__ = [
    "PUBLIC_API_PATHS",
    "create_shell_app",
    "mount_shell_routes",
]
