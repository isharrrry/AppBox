"""跨插件服务名常量与端口 Protocol（§4.4 唯一方向表）。

方向是单向的：
- `apphub-apps` 注册 `apphub.service-overlay-source`，`apphub-services` 消费；
- `apphub-services` 注册 `apphub.service-control` / `apphub.service-summary`，`apphub-apps` / `apphub-resource` 消费；
- `apphub-events`（或第三方替代实现）注册 `apphub.event-log`，壳 EventBus 与 `/api/events` 门面消费；
- 壳插件内核注册 `apphub.plugin-packages`，`apphub-apps` 消费。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

SERVICE_SERVICE_OVERLAY_SOURCE = "apphub.service-overlay-source"
SERVICE_SERVICE_CONTROL = "apphub.service-control"
SERVICE_SERVICE_SUMMARY = "apphub.service-summary"
SERVICE_EVENT_LOG = "apphub.event-log"
SERVICE_PLUGIN_PACKAGES = "apphub.plugin-packages"


@runtime_checkable
class EventLogProvider(Protocol):
    """事件日志存储提供方。"""

    def ingest(self, event: dict) -> None: ...

    def query(
        self,
        *,
        service_id: str = "",
        source: str = "",
        kind: str = "",
        level: str = "",
        q: str = "",
        limit: int = 80,
    ) -> list[dict]: ...

    def clear(self) -> int: ...


@runtime_checkable
class ServiceOverlaySourcePort(Protocol):
    """应用托管服务覆盖层数据源（bindings 表归 apphub-apps）。"""

    def augment_specs(self, base_specs: list[Any]) -> list[Any]: ...

    def overlay_signature(self) -> tuple: ...


@runtime_checkable
class ServiceControlPort(Protocol):
    """服务进程控制句柄（Supervisor 归 apphub-services）。"""

    def stop(self, service_id: str) -> dict: ...

    def is_running(self, service_id: str) -> bool: ...

    def reload_from_overlay(self) -> dict: ...


@runtime_checkable
class ServiceSummaryProvider(Protocol):
    """服务摘要扩展条目（给资源上报用）。"""

    def extensions(self) -> list[dict]: ...


@runtime_checkable
class PluginPackageBridge(Protocol):
    """应用包 → 插件部署桥（壳插件内核提供，始终存在）。"""

    def inspect_install(self, install_row: dict) -> dict: ...

    def deploy_from_install(self, install_row: dict, options: dict | None = None) -> dict: ...

    def on_version_activated(self, app_id: str, install_id: str) -> None: ...

    def on_install_uninstalled(self, app_id: str, install_id: str) -> None: ...


# 供插件注册 SearchProvider（Web 侧）时参考的纯数据结构别名。
SearchEntry = dict[str, Any]
SearchProviderFn = Callable[[str], list[SearchEntry]]

__all__ = [
    "SERVICE_SERVICE_OVERLAY_SOURCE",
    "SERVICE_SERVICE_CONTROL",
    "SERVICE_SERVICE_SUMMARY",
    "SERVICE_EVENT_LOG",
    "SERVICE_PLUGIN_PACKAGES",
    "EventLogProvider",
    "ServiceOverlaySourcePort",
    "ServiceControlPort",
    "ServiceSummaryProvider",
    "PluginPackageBridge",
    "SearchEntry",
    "SearchProviderFn",
]
