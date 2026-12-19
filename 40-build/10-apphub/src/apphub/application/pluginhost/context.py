"""PluginContext：封闭的 22 项插件上下文（§4.5 A 表）。

每次激活使用全新实例；`_valid=False` 后所有写方法第一行抛 `AppError(6029)`，
从根上挡住超时/停用/卸载后的迟到注册。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from apphub.application.pluginhost import model as M
from apphub.application.shared.errors import (
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_STATE,
    AppError,
)

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


class PluginActivation:
    """一次激活实例的令牌与句柄；`valid` 由宿主在超时/停用/卸载时置 False。"""

    __slots__ = ("plugin_id", "valid", "dispose", "ctx")

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        self.valid = True
        self.dispose: Callable[[], Any] | None = None
        self.ctx: "PluginContext | None" = None


class PluginContext:
    def __init__(self, *, plugin_id: str, activation: PluginActivation, host: Any) -> None:
        self._plugin_id = plugin_id
        self._activation = activation
        self._host = host
        self._logger = logging.getLogger(f"apphub.plugin.{plugin_id}")

    # ---------------------------------------------------------- 校验
    def _check(self) -> None:
        if not self._activation.valid:
            raise AppError(CODE_PLUGIN_STATE, "插件上下文已失效（已停用/超时/卸载）")

    # ---------------------------------------------------------- 只读属性（1-5）
    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def api_version(self) -> str:
        return M.PLUGIN_API_VERSION

    @property
    def data_dir(self) -> str:
        return str(self._host.settings_hub.plugin_data_dir(self._plugin_id))

    @property
    def host_paths(self) -> dict:
        return dict(self._host.host_paths)

    @property
    def platform(self):
        return self._host.platform_facade

    # ---------------------------------------------------------- 注册类（6-15）
    def register_router(self, router, *, prefix: str | None = None) -> None:
        self._check()
        if prefix is None:
            prefix = f"/api/ext/{self._plugin_id}"
        if not isinstance(prefix, str) or not prefix.startswith("/"):
            raise AppError(CODE_PLUGIN_CONFLICT, f"路由前缀必须以 / 开头：{prefix!r}", field="prefix")
        prefix = prefix.rstrip("/") or "/"
        allowed = {f"/api/ext/{self._plugin_id}", *self._host.official_prefixes(self._plugin_id)}
        if prefix not in allowed:
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"插件 {self._plugin_id} 无权绑定前缀 {prefix}（官方槽见静态表，第三方用 /api/ext/{self._plugin_id}）",
                field="prefix",
            )
        self._host.registry.register_router(self._plugin_id, prefix, router)

    def register_capability(self, definition: dict, handler: Callable[[dict], Any]) -> None:
        self._check()
        self._host.registry.register_capability(self._plugin_id, definition, handler)

    def register_service(self, name: str, obj: Any, *, priority: int | None = None) -> None:
        self._check()
        self._host.registry.register_service(self._plugin_id, name, obj, priority)

    def get_service(self, name: str, default: Any = None) -> Any:
        return self._host.registry.services.get(name, default)

    def has_service(self, name: str) -> bool:
        return self._host.registry.services.has(name)

    def log(self, level: str, message: str) -> None:
        self._check()
        self._logger.log(_LEVELS.get(str(level).lower(), logging.INFO), "[plugin:%s] %s", self._plugin_id, message)

    def emit_event(
        self,
        kind: str,
        text: str,
        *,
        service_id: str = "",
        data: dict | None = None,
        level: str = "info",
    ) -> None:
        self._check()
        self._host.event_bus.publish(
            kind=str(kind),
            text=str(text),
            service_id=str(service_id or ""),
            source=self._plugin_id,
            plugin_id=self._plugin_id,
            data=data,
            level=str(level or "info"),
        )

    def subscribe_events(self, handler: Callable[[dict], Any]) -> None:
        self._check()
        self._host.registry.subscribe(self._plugin_id, handler)

    def on_phase(self, phase: str, callback: Callable[[], Any], *, order: float = 0) -> None:
        self._check()
        self._host.registry.on_phase(self._plugin_id, phase, callback, order)

    def on_dispose(self, callback: Callable[[], Any]) -> None:
        self._check()
        self._host.registry.on_dispose(self._plugin_id, callback)

    def spawn_thread(self, fn: Callable, *args, **kwargs):
        self._check()
        kwargs.setdefault("name", f"plugin-{self._plugin_id}")
        return self._host.registry.spawn_thread(self._plugin_id, fn, *args, **kwargs)

    # ---------------------------------------------------------- 租约（17-18）
    def acquire_lease(self, reason: str) -> str:
        self._check()
        return self._host.registry.acquire_lease(self._plugin_id, reason)

    def release_lease(self, lease_id: str) -> None:
        self._check()
        self._host.registry.release_lease(self._plugin_id, lease_id)

    # ---------------------------------------------------------- 设置与凭据（19-22）
    def get_settings(self) -> dict:
        self._check()
        return self._host.settings_hub.get_values(self._plugin_id)

    def save_settings(self, patch: dict) -> dict:
        self._check()
        self._host.settings_hub.save(self._plugin_id, patch)
        return self._host.settings_hub.get_values(self._plugin_id)

    def credential_set(self, ref: str, value: str) -> None:
        self._check()
        self._host.settings_hub.credential_set(self._plugin_id, ref, value)

    def credential_get(self, ref: str) -> str:
        self._check()
        return self._host.settings_hub.credential_get(self._plugin_id, ref)


__all__ = ["PluginContext", "PluginActivation"]
