"""`/api/console/settings` 兼容门面（§4.7 第 5 条）。

分工：
- 壳直写 3 个宿主键：`token`、`bind_host`、`bind_port`（仍落 `config/console-settings.json`）；
- 已安装插件通过 `register_section(owner, getter, setter)` 提供旧字段（品牌键 → apphub-theme；
  服务标签/巡检键 → apphub-services）；
- 读：壳 3 键 + 各插件 section 合并；写：按字段路由到壳或对应 section，返回聚合与
  `restart_required`（仅 `bind_host`/`bind_port` 变化为 true）。
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from apphub.application.shared.errors import CODE_BAD_REQUEST, AppError
from apphub.adapters.outbound.console_settings import ConsoleSettingsStore

HOST_KEYS = ("token", "bind_host", "bind_port")
_HOST_EXPORT_KEYS = ("token_set", "token_hint", "bind_host", "bind_port", "loopback_only")


class ConsoleFacade:
    def __init__(self, store: ConsoleSettingsStore) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._sections: dict[str, tuple[Callable[[], dict], Callable[[dict], dict] | None]] = {}

    @property
    def store(self) -> ConsoleSettingsStore:
        return self._store

    def register_section(
        self,
        owner: str,
        getter: Callable[[], dict],
        setter: Callable[[dict], dict] | None = None,
    ) -> None:
        """登记插件提供的旧字段；同 owner 重登记覆盖（热重载用）。"""
        with self._lock:
            self._sections[owner] = (getter, setter)

    def unregister_section(self, owner: str) -> None:
        with self._lock:
            self._sections.pop(owner, None)

    def _host_view(self) -> dict:
        raw = self._store.get().to_dict()
        return {key: raw[key] for key in _HOST_EXPORT_KEYS if key in raw}

    def _section_view(self) -> tuple[dict, dict[str, str]]:
        merged: dict[str, Any] = {}
        field_owner: dict[str, str] = {}
        with self._lock:
            sections = list(self._sections.items())
        for owner, (getter, _setter) in sections:
            try:
                data = getter() or {}
            except Exception:  # noqa: BLE001 - 某个插件取设置失败不能拖垮整个门面
                continue
            if not isinstance(data, dict):
                continue
            for key, value in data.items():
                if key in HOST_KEYS or key in merged:
                    continue
                merged[key] = value
                field_owner[key] = owner
        return merged, field_owner

    def aggregate(self) -> dict:
        data = self._host_view()
        section, _owners = self._section_view()
        data.update(section)
        return data

    def apply(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise AppError(CODE_BAD_REQUEST, "设置补丁必须是对象", field="settings")
        host_patch = {key: patch[key] for key in HOST_KEYS if key in patch}
        rest = {key: value for key, value in patch.items() if key not in HOST_KEYS}
        _section_data, field_owner = self._section_view()
        before = self._store.get()
        restart = False
        if host_patch:
            try:
                after = self._store.update(host_patch)
            except (TypeError, ValueError) as exc:
                raise AppError(CODE_BAD_REQUEST, f"设置非法：{exc}", field="settings") from exc
            restart = (before.bind_host, before.bind_port) != (after.bind_host, after.bind_port)
        if rest:
            # 按插件分组后分别调用 setter；未知字段明确报 6010（不静默吞掉）
            grouped: dict[str, dict] = {}
            unknown: list[str] = []
            for key, value in rest.items():
                owner = field_owner.get(key)
                if owner is None:
                    unknown.append(key)
                    continue
                grouped.setdefault(owner, {})[key] = value
            if unknown:
                raise AppError(CODE_BAD_REQUEST, f"未知或未启用的设置项：{', '.join(sorted(unknown))}", field="settings")
            with self._lock:
                for owner, values in grouped.items():
                    _getter, setter = self._sections.get(owner, (None, None))
                    if setter is None:
                        raise AppError(CODE_BAD_REQUEST, f"插件 {owner} 的设置项当前只读", field="settings")
                    try:
                        setter(values)
                    except AppError:
                        raise
                    except (TypeError, ValueError) as exc:
                        raise AppError(CODE_BAD_REQUEST, f"设置非法：{exc}", field="settings") from exc
        data = self.aggregate()
        data["restart_required"] = bool(restart)
        return data


__all__ = ["ConsoleFacade", "HOST_KEYS"]
