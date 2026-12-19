"""SettingsHub：按插件分文件保存纯偏好设置（§4.7）。

- 每个插件一份 `data/plugin-data/<pluginId>/settings.json`，信封 `{schema, pluginId, revision, values}`；
- 临时文件 + fsync + `.bak` + `os.replace` 原子写；
- 保存前比对加载时指纹，不符回 `6035`；
- secret 字段（`type: "secret"` 或键名含 password/passwd/secret/token）强制剥离明文，
  转存 `Credentials`（引用键 `p-<pluginId>:<field>`），`settings.json` 只留引用标记；
- 首次激活可从 `config/console-settings.json` 的旧键**一次性**迁入（不双写）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_PLUGIN_CONFIG_CONFLICT,
    AppError,
)

SECRET_KEY_RE = re.compile(r"(password|passwd|secret|token)", re.IGNORECASE)
SCHEMA_ENVELOPE = 1

_FIELD_TYPES = ("string", "text", "number", "integer", "boolean", "select", "secret", "object", "array")


def _normalize_schema(schema: dict | None) -> dict[str, dict]:
    if not isinstance(schema, dict):
        return {}
    source = schema.get("fields") if isinstance(schema.get("fields"), dict) else schema
    return {str(key): dict(value) for key, value in source.items() if isinstance(value, dict)}


def is_secret_field(name: str, spec: dict | None = None) -> bool:
    spec = spec or {}
    if spec.get("type") == "secret":
        return True
    # 键名启发式只对字符串类字段生效：schema 已显式声明为 object/array/数值/布尔的字段
    # （例如 apphub-theme 的 custom_tokens 是 CSS 变量对象）不按凭据剥离。
    if spec.get("type") in ("object", "array", "number", "integer", "boolean"):
        return False
    return bool(SECRET_KEY_RE.search(name))


def _validate_value(field: str, value: Any, spec: dict) -> None:
    """按 schema 校验单个字段；失败抛 `AppError(6010)`（调用方转 6010）。"""
    kind = spec.get("type", "")
    if kind in ("", "any"):
        return
    if kind not in _FIELD_TYPES:
        raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 的 schema 类型非法：{kind}", field=field)
    if kind in ("string", "text", "secret"):
        if not isinstance(value, str):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是字符串", field=field)
        max_length = spec.get("maxLength") or spec.get("max_length")
        if isinstance(max_length, int) and len(value) > max_length:
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 超过最大长度 {max_length}", field=field)
        pattern = spec.get("pattern")
        if isinstance(pattern, str) and pattern:
            if not re.fullmatch(pattern, value):
                raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 格式不合法", field=field)
    elif kind in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是数字", field=field)
        if kind == "integer" and not isinstance(value, int):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是整数", field=field)
        minimum, maximum = spec.get("min"), spec.get("max")
        if minimum is not None and value < minimum:
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 不能小于 {minimum}", field=field)
        if maximum is not None and value > maximum:
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 不能大于 {maximum}", field=field)
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是布尔值", field=field)
    elif kind == "select":
        if value not in (spec.get("options") or spec.get("enum") or []):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 取值不在允许列表内", field=field)
    elif kind == "object":
        if not isinstance(value, dict):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是对象", field=field)
    elif kind == "array":
        if not isinstance(value, list):
            raise AppError(CODE_BAD_REQUEST, f"设置字段 {field} 必须是数组", field=field)


class SettingsHub:
    """按插件隔离的设置读写与凭据引用。"""

    def __init__(self, plugin_data_root: Path, credentials, *, schemas: dict[str, dict] | None = None) -> None:
        self._root = Path(plugin_data_root)
        self._credentials = credentials
        self._lock = threading.RLock()
        self._schemas: dict[str, dict[str, dict]] = {}
        # 字段级自定义校验器：键是 (plugin_id, field)，值是 validator(value) -> None。
        # 这是宿主内部测试/扩展点（供官方插件补 schema 表达不了的深度校验），不并入公开插件 SDK。
        self._validators: dict[tuple[str, str], Callable[[Any], None]] = {}
        for plugin_id, schema in (schemas or {}).items():
            self._schemas[plugin_id] = _normalize_schema(schema)

    # ---------------------------------------------------------- schema
    def register_schema(self, plugin_id: str, schema: dict | None) -> None:
        with self._lock:
            if schema:
                self._schemas[plugin_id] = _normalize_schema(schema)
            else:
                self._schemas.setdefault(plugin_id, {})

    def schema_for(self, plugin_id: str) -> dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._schemas.get(plugin_id, {}))

    # ---------------------------------------------------------- 字段级自定义校验器（internal）
    def register_validator(self, plugin_id: str, field: str, validator: Callable[[Any], None]) -> None:
        """登记字段级自定义校验器（宿主内部扩展点，不属于公开插件 SDK）。

        `validator(value)` 只对补丁里出现的非 None 值调用，时机是 schema 校验之后、
        落盘之前；校验器抛出的 `AppError` 原样上抛给调用方。同一 `(plugin_id, field)`
        重复登记时以后一次为准；插件停用/卸载时应调用 `clear_validators(plugin_id)`。
        """
        if not callable(validator):
            raise AppError(CODE_BAD_REQUEST, "字段校验器必须可调用", field="validator")
        with self._lock:
            self._validators[(str(plugin_id), str(field))] = validator

    def clear_validators(self, plugin_id: str) -> None:
        """清除某插件登记的全部字段级校验器（幂等）。"""
        owner = str(plugin_id)
        with self._lock:
            for key in [item for item in self._validators if item[0] == owner]:
                self._validators.pop(key, None)

    # ---------------------------------------------------------- 路径与读取
    def plugin_data_dir(self, plugin_id: str) -> Path:
        directory = self._root / plugin_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def settings_path(self, plugin_id: str) -> Path:
        return self.plugin_data_dir(plugin_id) / "settings.json"

    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def fingerprint(self, plugin_id: str) -> str:
        path = self.settings_path(plugin_id)
        try:
            return self._sha256_bytes(path.read_bytes())
        except OSError:
            return ""

    def _read_envelope(self, plugin_id: str) -> dict:
        path = self.settings_path(plugin_id)
        if not path.is_file():
            return {"schema": SCHEMA_ENVELOPE, "pluginId": plugin_id, "revision": 0, "values": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"schema": SCHEMA_ENVELOPE, "pluginId": plugin_id, "revision": 0, "values": {}}
        if not isinstance(raw, dict):
            return {"schema": SCHEMA_ENVELOPE, "pluginId": plugin_id, "revision": 0, "values": {}}
        values = raw.get("values") if isinstance(raw.get("values"), dict) else {}
        return {
            "schema": raw.get("schema", SCHEMA_ENVELOPE),
            "pluginId": plugin_id,
            "revision": int(raw.get("revision") or 0),
            "values": dict(values),
        }

    def _credential_ref(self, plugin_id: str, field: str) -> str:
        return f"p-{plugin_id}:{field}"

    def _public_view(self, plugin_id: str, raw_values: dict) -> dict:
        schema = self._schemas.get(plugin_id, {})
        values: dict[str, Any] = {}
        secrets_state: dict[str, bool] = {}
        for field, spec in schema.items():
            if is_secret_field(field, spec):
                secrets_state[field] = bool(self._credentials.get(self._credential_ref(plugin_id, field)))
                values[field] = ""
            elif field in raw_values:
                values[field] = raw_values[field]
            elif "default" in spec:
                values[field] = spec["default"]
        for field, value in raw_values.items():
            if field in schema:
                continue
            if isinstance(value, dict) and "credential_ref" in value:
                secrets_state[field] = bool(self._credentials.get(self._credential_ref(plugin_id, field)))
                values[field] = ""
            elif SECRET_KEY_RE.search(field):
                secrets_state[field] = bool(self._credentials.get(self._credential_ref(plugin_id, field)))
                values[field] = ""
            else:
                values[field] = value
        return {"values": values, "secrets": secrets_state}

    def get_snapshot(self, plugin_id: str) -> dict:
        with self._lock:
            envelope = self._read_envelope(plugin_id)
            view = self._public_view(plugin_id, envelope["values"])
            fingerprint = self.fingerprint(plugin_id)
            return {
                "pluginId": plugin_id,
                "schema": envelope["schema"],
                "revision": envelope["revision"],
                "fingerprint": fingerprint,
                "values": view["values"],
                "secrets": view["secrets"],
                "schemaDef": copy.deepcopy(self._schemas.get(plugin_id, {})),
            }

    def get_values(self, plugin_id: str, *, include_secrets: bool = False) -> dict:
        """给插件上下文用：非 secret 按 schema 默认补齐；secret 默认不回明文。"""
        with self._lock:
            envelope = self._read_envelope(plugin_id)
            schema = self._schemas.get(plugin_id, {})
            raw_values = envelope["values"]
            result: dict[str, Any] = {}
            for field, spec in schema.items():
                if is_secret_field(field, spec):
                    result[field] = (
                        self._credentials.get(self._credential_ref(plugin_id, field)) if include_secrets else ""
                    )
                elif field in raw_values:
                    result[field] = raw_values[field]
                elif "default" in spec:
                    result[field] = copy.deepcopy(spec["default"])
            for field, value in raw_values.items():
                if field in schema:
                    continue
                if isinstance(value, dict) and "credential_ref" in value:
                    if include_secrets:
                        result[field] = self._credentials.get(self._credential_ref(plugin_id, field))
                    continue
                result[field] = copy.deepcopy(value)
            return result

    # ---------------------------------------------------------- 写入
    def _atomic_write(self, plugin_id: str, envelope: dict) -> None:
        path = self.settings_path(plugin_id)
        payload = json.dumps(envelope, ensure_ascii=False, indent=2).encode("utf-8")
        staging = path.with_name(f".{path.name}.tmp")
        with staging.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_file():
            try:
                path.with_name(path.name + ".bak").write_bytes(path.read_bytes())
            except OSError:
                pass
        os.replace(staging, path)

    def save(self, plugin_id: str, patch: dict, *, fingerprint: str | None = None) -> dict:
        if not isinstance(patch, dict):
            raise AppError(CODE_BAD_REQUEST, "设置补丁必须是对象", field="values")
        with self._lock:
            path = self.settings_path(plugin_id)
            current_fp = self.fingerprint(plugin_id)
            if fingerprint is not None and fingerprint != current_fp:
                raise AppError(
                    CODE_PLUGIN_CONFIG_CONFLICT,
                    f"插件 {plugin_id} 的设置文件已被外部修改（指纹不符），请重新载入后再保存",
                    field="fingerprint",
                )
            envelope = self._read_envelope(plugin_id)
            schema = self._schemas.get(plugin_id, {})
            raw_values = dict(envelope["values"])
            validators = {
                field: validator
                for (owner, field), validator in self._validators.items()
                if owner == plugin_id
            }
            # 先整包校验再落盘：schema 校验之后调用插件声明的字段级校验器，任一字段不合法
            # 直接抛 AppError，不会留下「前一个 secret 字段已写进凭据、后一个字段才失败」的半截状态。
            for field, value in patch.items():
                field = str(field)
                spec = schema.get(field)
                if schema and spec is None:
                    raise AppError(CODE_BAD_REQUEST, f"插件 {plugin_id} 没有设置项 {field}", field=field)
                if spec is not None and value is not None:
                    _validate_value(field, value, spec)
                validator = validators.get(field)
                # None 表示「删除显式值、回落到 schema 默认值」，与 schema 校验一致不拦截。
                if validator is not None and value is not None:
                    validator(value)
            for field, value in patch.items():
                field = str(field)
                spec = schema.get(field)
                secret = is_secret_field(field, spec)
                if secret:
                    # 空串 = 不改（界面上留空表示保留原令牌）；非空 = 覆盖写凭据。
                    if isinstance(value, str) and value != "":
                        self._credentials.set(self._credential_ref(plugin_id, field), value)
                    raw_values[field] = {"credential_ref": self._credential_ref(plugin_id, field)}
                    continue
                if value is None and spec is not None and "default" in spec:
                    raw_values[field] = spec["default"]
                elif value is None:
                    raw_values.pop(field, None)
                else:
                    # 保证落盘内容一定是合法 JSON（拒绝 datetime/NaN 等）
                    json.dumps(value, allow_nan=False)
                    raw_values[field] = value
            envelope["values"] = raw_values
            envelope["revision"] = int(envelope.get("revision") or 0) + 1
            self._atomic_write(plugin_id, envelope)
            view = self._public_view(plugin_id, raw_values)
            return {
                "pluginId": plugin_id,
                "schema": envelope["schema"],
                "revision": envelope["revision"],
                "fingerprint": self.fingerprint(plugin_id),
                "values": view["values"],
                "secrets": view["secrets"],
                "schemaDef": copy.deepcopy(schema),
            }

    def reset(self, plugin_id: str) -> dict:
        """恢复默认：删掉 values 里的用户键（保留 schema 默认值定义）。"""
        with self._lock:
            envelope = self._read_envelope(plugin_id)
            envelope["values"] = {}
            envelope["revision"] = int(envelope.get("revision") or 0) + 1
            self._atomic_write(plugin_id, envelope)
            return self.get_snapshot(plugin_id)

    # ---------------------------------------------------------- 旧键一次性迁移
    def migrate_from_legacy(self, plugin_id: str, mapping: dict[str, str], legacy_path: Path) -> dict:
        """把 `console-settings.json` 的旧键一次性搬进本插件 settings.json（不双写旧文件）。

        `mapping` 为 `{新设置字段: 旧文件字段}`；只在插件设置尚无该键且旧文件有非空值时迁入。
        """
        legacy_path = Path(legacy_path)
        if not legacy_path.is_file():
            return {}
        try:
            legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(legacy, dict):
            return {}
        with self._lock:
            envelope = self._read_envelope(plugin_id)
            values = dict(envelope["values"])
            patch: dict[str, Any] = {}
            for new_field, old_field in mapping.items():
                if new_field in values:
                    continue
                if old_field in legacy and legacy[old_field] is not None:
                    patch[new_field] = legacy[old_field]
            if not patch:
                return {}
            try:
                self.save(plugin_id, patch)
            except AppError:
                return {}
            return patch

    # ---------------------------------------------------------- 插件私有凭证
    def credential_set(self, plugin_id: str, ref: str, value: str) -> None:
        self._credentials.set(self._credential_ref(plugin_id, str(ref)), str(value or ""))

    def credential_get(self, plugin_id: str, ref: str) -> str:
        return self._credentials.get(self._credential_ref(plugin_id, str(ref)))

    def credential_delete(self, plugin_id: str, ref: str) -> None:
        self._credentials.delete(self._credential_ref(plugin_id, str(ref)))


__all__ = ["SettingsHub", "is_secret_field", "SECRET_KEY_RE"]
