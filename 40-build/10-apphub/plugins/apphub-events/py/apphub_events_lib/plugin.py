"""apphub-events 官方插件入口（startup）。

只做四件事：创建事件日志提供方、注册跨插件服务 `apphub.event-log`、挂载清空路由、
登记释放回调。不依赖 Supervisor 或任何其它服务插件，内存缓冲模式独立可用。
"""

from __future__ import annotations

from fastapi import APIRouter

from apphub.plugin_sdk import SERVICE_EVENT_LOG, envelope

from .provider import RingEventLog, normalize_settings

PLUGIN_ID = "apphub-events"
CLEAR_PREFIX = "/api/ext/apphub-events"


def _build_clear_router(provider: RingEventLog) -> APIRouter:
    router = APIRouter()

    def _clear() -> dict:
        # 只清插件自己的缓冲/库，不碰壳内置的 500 条诊断环形缓冲。
        return envelope(data={"cleared": provider.clear()})

    @router.get("/clear")
    def clear_get() -> dict:
        return _clear()

    @router.post("/clear")
    def clear_post() -> dict:
        return _clear()

    return router


def register(ctx) -> callable:
    provider = RingEventLog(data_dir=ctx.data_dir, settings_getter=ctx.get_settings)
    ctx.register_service(SERVICE_EVENT_LOG, provider)
    ctx.register_router(_build_clear_router(provider), prefix=CLEAR_PREFIX)
    ctx.on_dispose(provider.close)
    ctx.log("info", "事件日志插件已激活（内存缓冲，无服务插件也独立可用）")

    disposed = False

    def dispose() -> None:
        # 返回给宿主的 dispose 与 on_dispose 都指向 provider.close；用布尔标记保证幂等。
        nonlocal disposed
        if disposed:
            return
        disposed = True
        provider.close()

    return dispose


__all__ = ["register", "RingEventLog", "normalize_settings", "PLUGIN_ID", "CLEAR_PREFIX"]
