"""壳薄门面：`GET /api/events`。

事件存储归 `apphub-events`（或第三方替代实现）插件；壳只按服务名取当前 provider
并转发查询参数，不在壳里保留第二份事件存储。没有 provider 时统一回 6025。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from apphub.adapters.inbound.shell_http.envelope import envelope
from apphub.application.shared.errors import CODE_PLUGIN_NOT_ENABLED, AppError
from apphub.plugin_sdk.ports import SERVICE_EVENT_LOG


def _service(runtime: Any, name: str) -> Any:
    services = getattr(runtime, "services", None)
    if services is None:
        return None
    getter = getattr(services, "get", None)
    if callable(getter):
        try:
            return getter(name)
        except Exception:  # noqa: BLE001
            return None
    if isinstance(services, dict):
        return services.get(name)
    return None


def register_events_routes(app: FastAPI, *, runtime: Any) -> None:
    @app.get("/api/events")
    def list_events(
        service_id: str = "",
        source: str = "",
        kind: str = "",
        level: str = "",
        q: str = "",
        limit: int = 80,
    ) -> dict:
        provider = _service(runtime, SERVICE_EVENT_LOG)
        query_fn = getattr(provider, "query", None) if provider is not None else None
        if not callable(query_fn):
            raise AppError(
                CODE_PLUGIN_NOT_ENABLED,
                "事件日志插件未安装或未启用",
                field="provider",
            )
        # 与旧 api.py 一致：limit 默认 80，夹在 1..300，防止一次拉爆内存。
        actual = max(1, min(int(limit), 300))
        events = query_fn(
            service_id=service_id,
            source=source,
            kind=kind,
            level=level,
            q=q,
            limit=actual,
        )
        if isinstance(events, dict):
            events = events.get("events")
        return envelope(data={"events": list(events or [])})


__all__ = ["register_events_routes"]
