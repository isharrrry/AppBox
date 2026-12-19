"""壳只读路由：`GET /api/health`（计划 Task 2.4）。"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from fastapi import FastAPI

from apphub.adapters.inbound.shell_http.envelope import envelope
from apphub.plugin_sdk.ports import SERVICE_SERVICE_CONTROL

logger = logging.getLogger("apphub.http")


def _service(runtime: Any, name: str) -> Any:
    """从 runtime.services 取命名服务；duck-type 兼容 ServiceRegistry 与最小 fake。"""
    services = getattr(runtime, "services", None)
    if services is None:
        return None
    getter = getattr(services, "get", None)
    if callable(getter):
        try:
            return getter(name)
        except Exception:  # noqa: BLE001 - 健康检查不能因服务解析失败而 500
            return None
    if isinstance(services, dict):
        return services.get(name)
    return None


def _watchdog_health(runtime: Any) -> dict:
    """看门狗状态由服务控制插件可选提供；未提供时给中性默认值。"""
    default = {"running": False, "interval_s": 0}
    control = _service(runtime, SERVICE_SERVICE_CONTROL)
    health_fn = getattr(control, "health", None) if control is not None else None
    if not callable(health_fn):
        return default
    try:
        info = health_fn()
    except Exception:  # noqa: BLE001 - 插件健康查询异常不拖垮壳 health
        logger.warning("读取服务控制健康状态失败", exc_info=True)
        return default
    if not isinstance(info, dict):
        return default
    interval: float = 0.0
    raw_interval = info.get("interval_s", 0)
    try:
        interval = float(raw_interval or 0)
    except (TypeError, ValueError):
        interval = 0.0
    return {"running": bool(info.get("running", False)), "interval_s": interval}


def register_health_routes(app: FastAPI, *, runtime: Any, started_at: float) -> None:
    @app.get("/api/health")
    def health() -> dict:
        data = {
            "status": "ok",
            "uptime_s": round(time.time() - started_at, 1),
            "watchdog": _watchdog_health(runtime),
            "server_time": datetime.now().isoformat(timespec="seconds"),
            # 前端 5s 轮询它：变化才重拉 /api/plugins，避免每次全量比对。
            "plugins_revision": int(getattr(runtime, "revision", 0) or 0),
            "profile": str(getattr(runtime, "profile", "") or ""),
            "safe_mode": bool(getattr(runtime, "is_safe_mode", False)),
        }
        return envelope(data=data)


__all__ = ["register_health_routes"]
