"""能力注册表：FQN `apphub:<pluginId>:<object>.<action>`、危险确认、超时与 JSON 预检。"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from decimal import Decimal
from typing import Any, Callable

from apphub.application.pluginhost.manifest import is_valid_fqn
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_ACTIVATE,
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_NOT_ENABLED,
    AppError,
)

DEFAULT_CAPABILITY_TIMEOUT_S = 5.0


def validate_json_value(value: Any, *, depth: int = 0) -> Any:
    """返回值 JSON 白名单预检：拒 datetime/NaN/Infinity/bytes/自定义对象。"""
    if depth > 60:
        raise AppError(CODE_BAD_REQUEST, "能力返回值嵌套过深（超过 60 层）")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise AppError(CODE_BAD_REQUEST, "能力返回值包含 NaN/Infinity（不是合法 JSON）")
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, dt_time)):
        raise AppError(CODE_BAD_REQUEST, "能力返回值不能包含日期时间对象，请先转成字符串")
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise AppError(CODE_BAD_REQUEST, "能力返回值不能包含二进制字节，请先编码为字符串")
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise AppError(CODE_BAD_REQUEST, "能力返回值对象的键必须是字符串")
            out[key] = validate_json_value(item, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [validate_json_value(item, depth=depth + 1) for item in value]
    raise AppError(CODE_BAD_REQUEST, f"能力返回值包含不可序列化类型：{type(value).__name__}")


@dataclass
class CapabilityEntry:
    fqn: str
    owner: str
    object: str
    action: str
    title: str = ""
    description: str = ""
    dangerous: bool = False
    handler: Callable[[dict], Any] | None = None
    meta: dict = field(default_factory=dict)

    def to_dict(self, *, bound: bool = True) -> dict:
        return {
            "fqn": self.fqn,
            "plugin_id": self.owner,
            "object": self.object,
            "action": self.action,
            "title": self.title,
            "description": self.description,
            "dangerous": self.dangerous,
            "bound": bound,
            "schema": self.meta.get("schema"),
        }


class CapabilityRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, CapabilityEntry] = {}

    def register(
        self,
        owner: str,
        definition: dict,
        handler: Callable[[dict], Any],
    ) -> CapabilityEntry:
        if not isinstance(definition, dict):
            raise AppError(CODE_BAD_REQUEST, "capability definition 必须是对象", field="definition")
        obj = str(definition.get("object") or "").strip()
        action = str(definition.get("action") or "").strip()
        fqn = f"apphub:{owner}:{obj}.{action}"
        if not is_valid_fqn(fqn):
            raise AppError(CODE_BAD_REQUEST, f"capability FQN 不合法：{fqn}", field="fqn")
        if not callable(handler):
            raise AppError(CODE_BAD_REQUEST, "capability handler 必须可调用", field="handler")
        entry = CapabilityEntry(
            fqn=fqn,
            owner=owner,
            object=obj,
            action=action,
            title=str(definition.get("title") or ""),
            description=str(definition.get("description") or ""),
            dangerous=bool(definition.get("dangerous", False)),
            handler=handler,
            meta={"schema": definition.get("schema")},
        )
        with self._lock:
            existing = self._entries.get(fqn)
            if existing is not None:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"capability 冲突：{fqn} 已由 {existing.owner} 注册",
                    field="fqn",
                )
            self._entries[fqn] = entry
        return entry

    def unregister_owner(self, owner: str) -> None:
        with self._lock:
            for fqn in [key for key, entry in self._entries.items() if entry.owner == owner]:
                self._entries.pop(fqn, None)

    def get(self, fqn: str) -> CapabilityEntry | None:
        with self._lock:
            return self._entries.get(fqn)

    def list_entries(self, *, owner: str | None = None) -> list[CapabilityEntry]:
        with self._lock:
            entries = list(self._entries.values())
        if owner is not None:
            entries = [entry for entry in entries if entry.owner == owner]
        entries.sort(key=lambda item: item.fqn)
        return entries

    def invoke(
        self,
        fqn: str,
        args: dict | None = None,
        confirm: bool = False,
        *,
        timeout_s: float = DEFAULT_CAPABILITY_TIMEOUT_S,
    ) -> Any:
        entry = self.get(fqn)
        if entry is None or entry.handler is None:
            raise AppError(CODE_PLUGIN_NOT_ENABLED, f"能力未注册或所属插件未启用：{fqn}", field="fqn")
        if entry.dangerous and confirm is not True:
            raise AppError(
                CODE_BAD_REQUEST,
                f"「{entry.title or fqn}」是危险操作，必须显式 confirm=true 才执行",
                field="confirm",
            )
        payload = args if isinstance(args, dict) else {}
        if args is not None and not isinstance(args, dict):
            raise AppError(CODE_BAD_REQUEST, "能力参数 args 必须是对象", field="args")
        result_box: dict[str, Any] = {}
        error_box: dict[str, BaseException] = {}

        def run() -> None:
            try:
                result_box["value"] = entry.handler(payload)
            except BaseException as exc:  # noqa: BLE001 - 原样回传给调用线程
                error_box["error"] = exc

        worker = threading.Thread(target=run, name=f"cap-{fqn}", daemon=True)
        worker.start()
        worker.join(timeout=max(0.1, float(timeout_s)))
        if worker.is_alive():
            raise AppError(CODE_PLUGIN_ACTIVATE, f"能力调用超时（{timeout_s:.0f}s）：{fqn}", field="fqn")
        if "error" in error_box:
            error = error_box["error"]
            if isinstance(error, AppError):
                raise error
            if isinstance(error, ValueError):
                raise AppError(CODE_BAD_REQUEST, str(error), field="args") from error
            raise error
        return validate_json_value(result_box.get("value"))


__all__ = ["CapabilityRegistry", "CapabilityEntry", "validate_json_value", "DEFAULT_CAPABILITY_TIMEOUT_S"]
