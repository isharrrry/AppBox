"""`apphub.yaml` / `apphub.yml` 包清单的识别、校验与 ServiceSpec 转换。

硬约束（见《API契约》§5）：
- 只认包根这一份清单；`apphub.yaml` 与 `apphub.yml` 并存直接报冲突；
- 校验 schemaVersion、appId、version、services[].id 唯一、modes 非空；
- 禁止 `cmd` / `shell` 之类走 shell 的字段；
- executable / cwd / entry 必须落在包根内（规范路径校验，防越界）；
- 端口必须合法（1..65535）；
- 映射到 `ServiceSpec`：id = `app-<app_id>-<bundle_service_id>`，ModeSpec 只走
  结构化启动（executable/args/cwd/ports/url/env/inherit_env=False）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from apphub.application.shared.errors import (
    CODE_DEPLOY_MANIFEST,
    CODE_PLUGIN_PACKAGE,
    AppError,
)
from apphub.application.shared.models import ModeSpec, ServiceSpec
from apphub.plugin_sdk import load_yaml

MANIFEST_YAML = "apphub.yaml"
MANIFEST_YML = "apphub.yml"
SUPPORTED_SCHEMA_VERSION = 1

# 契约只要求 id 唯一/非空；这里仅挡住空白、路径分隔符与 URL 保留字符，允许中文名。
_FORBIDDEN_ID_CHARS = re.compile(r"[\s/\\:?#]")


def _valid_identifier(value: str, *, max_len: int = 64) -> bool:
    text = str(value or "")
    return bool(text) and len(text) <= max_len and not _FORBIDDEN_ID_CHARS.search(text) and ".." not in text


def _fail(message: str, *, field_name: str = "manifest") -> AppError:
    return AppError(CODE_DEPLOY_MANIFEST, message, field=field_name)


def _as_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no", ""):
            return False
    raise _fail(f"{field_name} 必须是布尔值：{value!r}", field_name=field_name)


def _as_positive_float(value: Any, *, default: float, field_name: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise _fail(f"{field_name} 必须是数字", field_name=field_name)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise _fail(f"{field_name} 必须是数字：{value!r}", field_name=field_name) from exc
    if number <= 0:
        raise _fail(f"{field_name} 必须大于 0：{number}", field_name=field_name)
    return number


def _resolve_inside(root: Path, raw: Any, *, field_name: str) -> tuple[str, Path]:
    """把清单里的相对路径解析到包根内；绝对路径 / `..` 越界一律拒绝。"""
    text = str(raw or "").strip()
    if not text:
        raise _fail(f"{field_name} 不能为空", field_name=field_name)
    if text.startswith(("/", "\\")) or (len(text) >= 2 and text[1] == ":"):
        raise _fail(f"{field_name} 必须是包内相对路径：{text}", field_name=field_name)
    if ":" in text:
        raise _fail(f"{field_name} 不能包含盘符或冒号：{text}", field_name=field_name)
    resolved = (root / text).resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise _fail(f"{field_name} 越出包根目录：{text}", field_name=field_name) from exc
    rel = relative.as_posix() if relative != Path(".") else "."
    return rel, resolved


@dataclass(frozen=True)
class BundleMode:
    key: str
    label: str
    executable: str
    executable_path: Path
    args: tuple[str, ...]
    cwd: str
    cwd_path: Path
    ports: tuple[int, ...]
    url: str
    env: dict[str, str] = field(default_factory=dict)
    ports_fixed: bool = True

    def to_mode_spec(self) -> ModeSpec:
        return ModeSpec(
            key=self.key,
            label=self.label,
            cwd=str(self.cwd_path),
            cmd="",
            ports=self.ports,
            url=self.url,
            env=dict(self.env),
            ports_fixed=self.ports_fixed,
            executable=str(self.executable_path),
            args=self.args,
            inherit_env=False,
        )

    def to_view(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "executable": self.executable,
            "args": list(self.args),
            "cwd": self.cwd,
            "ports": list(self.ports),
            "url": self.url,
            "env": dict(self.env),
            "inherit_env": False,
        }

    def to_definition(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "executable": self.executable,
            "args": list(self.args),
            "cwd": self.cwd,
            "ports": list(self.ports),
            "url": self.url,
            "env": dict(self.env),
            "ports_fixed": self.ports_fixed,
        }


@dataclass(frozen=True)
class BundleService:
    id: str
    label: str
    group: str
    note: str
    default_mode: str
    watchdog: bool
    interval_s: float
    startup_timeout_s: float
    icon: str
    modes: dict[str, BundleMode]

    def to_definition(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "group": self.group,
            "note": self.note,
            "default_mode": self.default_mode,
            "watchdog": self.watchdog,
            "interval_s": self.interval_s,
            "startup_timeout_s": self.startup_timeout_s,
            "icon": self.icon,
            "modes": {key: mode.to_definition() for key, mode in self.modes.items()},
        }


@dataclass(frozen=True)
class BundlePluginDecl:
    """`apphub.yaml` 里 `plugins[]` 的声明（只描述包内位置，不在此处加载插件清单）。

    真正的插件清单解析与 `format` 兜底放在 `detect_plugin_bundles`（§5.2），
    这里只负责把声明形状校验干净并进指纹，保证服务清单解析不会被坏声明拖垮。
    """

    path: str = ""
    manifest: str = ""
    auto_enable: bool = True
    depends_on_app: bool = True

    def to_definition(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "manifest": self.manifest,
            "auto_enable": self.auto_enable,
            "depends_on_app": self.depends_on_app,
        }


@dataclass(frozen=True)
class BundleManifest:
    schema_version: int
    app_id: str
    version: str
    entry: str
    services: tuple[BundleService, ...]
    root: Path
    plugins: tuple[BundlePluginDecl, ...] = ()
    path: Path | None = None
    fingerprint: str = ""

    def service(self, bundle_service_id: str) -> BundleService | None:
        for item in self.services:
            if item.id == bundle_service_id:
                return item
        return None

    def stable_service_id(self, bundle_service_id: str) -> str:
        return f"app-{self.app_id}-{bundle_service_id}"

    def to_service_spec(self, service: BundleService) -> ServiceSpec:
        return ServiceSpec(
            id=self.stable_service_id(service.id),
            label=service.label,
            group=service.group,
            note=service.note,
            modes={key: mode.to_mode_spec() for key, mode in service.modes.items()},
            default_mode=service.default_mode,
            watchdog=service.watchdog,
            interval_s=service.interval_s,
            startup_timeout_s=service.startup_timeout_s,
            icon=service.icon,
            managed_by_app=self.app_id,
        )

    def to_definition(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "appId": self.app_id,
            "version": self.version,
            "entry": self.entry,
            "services": [service.to_definition() for service in self.services],
            # 插件声明按 (path, manifest) 排序，避免仅调整声明顺序就改指纹。
            "plugins": [
                item.to_definition()
                for item in sorted(self.plugins, key=lambda plugin: (plugin.path, plugin.manifest))
            ],
        }


def _fingerprint_of(definition: dict[str, Any]) -> str:
    text = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_no_shell_fields(mode_raw: dict[str, Any], *, where: str) -> None:
    """禁止 cmd / shell：包内服务只能结构化启动，避免拼接 shell 命令。"""
    for forbidden in ("cmd", "shell"):
        if forbidden in mode_raw:
            raise _fail(f"{where}: 禁止使用 {forbidden}，只能通过 executable 直接启动")


def _parse_ports(raw: Any, *, where: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise _fail(f"{where}: ports 必须是端口号列表")
    ports: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            raise _fail(f"{where}: 端口号必须是 1..65535 的整数：{item!r}")
        try:
            port = int(item)
        except (TypeError, ValueError) as exc:
            raise _fail(f"{where}: 端口号必须是 1..65535 的整数：{item!r}") from exc
        if not (1 <= port <= 65535):
            raise _fail(f"{where}: 端口号越界：{port}（允许 1..65535）")
        ports.append(port)
    return tuple(ports)


def _parse_args(raw: Any, *, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise _fail(f"{where}: args 必须是参数数组（列表）")
    args: list[str] = []
    for item in raw:
        if isinstance(item, (dict, list, tuple)) or item is None:
            raise _fail(f"{where}: args 里只能是标量参数：{item!r}")
        args.append(str(item))
    return tuple(args)


def _parse_env(raw: Any, *, where: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail(f"{where}: env 必须是映射")
    env: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name:
            raise _fail(f"{where}: env 里有空键")
        if isinstance(value, (dict, list, tuple)):
            raise _fail(f"{where}: env.{name} 必须是标量值")
        env[name] = "" if value is None else str(value)
    return env


def _parse_mode(
    root: Path, key: str, raw: Any, *, service_id: str
) -> BundleMode:
    where = f"{service_id}.{key}"
    if not isinstance(raw, dict):
        raise _fail(f"{where}: 启动方式必须是映射")
    ensure_no_shell_fields(raw, where=where)

    executable_raw = raw.get("executable")
    if not isinstance(executable_raw, str) or not executable_raw.strip():
        raise _fail(f"{where}: 缺少 executable（必须是包内相对路径）", field_name="executable")
    executable_rel, executable_path = _resolve_inside(
        root, executable_raw, field_name=f"{where}.executable"
    )

    cwd_raw = raw.get("cwd", ".")
    if cwd_raw is None or str(cwd_raw).strip() == "":
        cwd_raw = "."
    cwd_rel, cwd_path = _resolve_inside(root, cwd_raw, field_name=f"{where}.cwd")

    args = _parse_args(raw.get("args"), where=where)
    ports = _parse_ports(raw.get("ports"), where=where)
    env = _parse_env(raw.get("env"), where=where)
    url = str(raw.get("url") or "").strip()
    label = str(raw.get("label") or key).strip() or key
    ports_fixed = _as_bool(raw.get("ports_fixed", True), field_name=f"{where}.ports_fixed")
    return BundleMode(
        key=key,
        label=label,
        executable=executable_rel,
        executable_path=executable_path,
        args=args,
        cwd=cwd_rel,
        cwd_path=cwd_path,
        ports=ports,
        url=url,
        env=env,
        ports_fixed=ports_fixed,
    )


def _parse_service(root: Path, raw: Any, index: int) -> BundleService:
    if not isinstance(raw, dict):
        raise _fail(f"services 第 {index} 项必须是映射")
    service_id = str(raw.get("id") or "").strip()
    if not service_id:
        raise _fail(f"services 第 {index} 项缺少 id", field_name="services")
    if not _valid_identifier(service_id):
        raise _fail(
            f"服务 id 非法（不能含空白/路径分隔符且长度不超过 64）：{service_id}",
            field_name="services",
        )
    raw_modes = raw.get("modes")
    if not isinstance(raw_modes, dict) or not raw_modes:
        raise _fail(f"{service_id}: modes 必须是非空映射", field_name="modes")
    modes: dict[str, BundleMode] = {}
    for key, mode_raw in raw_modes.items():
        mode_key = str(key or "").strip()
        if not mode_key:
            raise _fail(f"{service_id}: modes 里有空键", field_name="modes")
        modes[mode_key] = _parse_mode(root, mode_key, mode_raw, service_id=service_id)

    default_mode = str(raw.get("default_mode") or "").strip() or next(iter(modes))
    if default_mode not in modes:
        raise _fail(
            f"{service_id}: default_mode={default_mode!r} 不在 modes 里",
            field_name="default_mode",
        )
    label = str(raw.get("label") or service_id).strip() or service_id
    group = str(raw.get("group") or "应用服务").strip() or "应用服务"
    note = str(raw.get("note") or "").strip()
    icon = str(raw.get("icon") or "").strip()
    watchdog = _as_bool(raw.get("watchdog", False), field_name=f"{service_id}.watchdog")
    interval_s = _as_positive_float(
        raw.get("interval_s"), default=5.0, field_name=f"{service_id}.interval_s"
    )
    startup_timeout_s = _as_positive_float(
        raw.get("startup_timeout_s"),
        default=90.0,
        field_name=f"{service_id}.startup_timeout_s",
    )
    return BundleService(
        id=service_id,
        label=label,
        group=group,
        note=note,
        default_mode=default_mode,
        watchdog=watchdog,
        interval_s=interval_s,
        startup_timeout_s=startup_timeout_s,
        icon=icon,
        modes=modes,
    )


_PLUGIN_DECL_KEYS = frozenset({"path", "manifest", "auto_enable", "depends_on_app"})


def _fail_plugin_package(message: str, *, field_name: str = "plugins") -> AppError:
    """插件声明结构/越界错误统一 6033（与 `plugin_sdk.detect_plugin_bundles` 同口径）。"""
    return AppError(CODE_PLUGIN_PACKAGE, message, field=field_name)


def _resolve_plugin_path(root: Path, raw: Any, *, field_name: str) -> str:
    """解析 `plugins[].path` / `plugins[].manifest`：必须是包根内的相对路径。"""
    if not isinstance(raw, str):
        raise _fail_plugin_package(f"{field_name} 必须是字符串路径：{raw!r}", field_name=field_name)
    text = raw.strip().replace("\\", "/")
    if not text:
        raise _fail_plugin_package(f"{field_name} 不能为空", field_name=field_name)
    if text.startswith("/") or ":" in text.split("/")[0]:
        raise _fail_plugin_package(f"{field_name} 必须是包内相对路径：{raw}", field_name=field_name)
    parts = text.split("/")
    if any(part in ("", "..") for part in parts):
        raise _fail_plugin_package(f"{field_name} 不许包含 .. 或空段：{raw}", field_name=field_name)
    resolved = (root / text).resolve()
    try:
        relative = resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise _fail_plugin_package(f"{field_name} 越出包根目录：{raw}", field_name=field_name) from exc
    return relative.as_posix() if relative != Path(".") else "."


def _parse_plugin_decls(root: Path, raw: Any) -> tuple[BundlePluginDecl, ...]:
    """解析 `plugins` 列表；字段类型错/未知键/二选一违例/越界都抛 6033。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _fail_plugin_package("plugins 必须是列表", field_name="plugins")
    result: list[BundlePluginDecl] = []
    for index, item in enumerate(raw):
        where = f"plugins[{index}]"
        if not isinstance(item, dict):
            raise _fail_plugin_package(f"{where} 必须是映射", field_name=where)
        unknown = set(item) - _PLUGIN_DECL_KEYS
        if unknown:
            raise _fail_plugin_package(f"{where} 含未知键：{sorted(unknown)}", field_name=where)
        has_path = "path" in item and item.get("path") not in (None, "")
        has_manifest = "manifest" in item and item.get("manifest") not in (None, "")
        if has_path == has_manifest:
            raise _fail_plugin_package(
                f"{where} 必须且只能给 path 或 manifest 之一", field_name=where
            )
        path_rel = ""
        manifest_rel = ""
        if has_path:
            path_rel = _resolve_plugin_path(root, item.get("path"), field_name=f"{where}.path")
        else:
            manifest_rel = _resolve_plugin_path(
                root, item.get("manifest"), field_name=f"{where}.manifest"
            )
        auto_enable = item.get("auto_enable", True)
        depends_on_app = item.get("depends_on_app", True)
        # 只接受严格布尔值：字符串 "yes"/数字 1 这类含糊写法按字段类型错误处理。
        if not isinstance(auto_enable, bool):
            raise _fail_plugin_package(
                f"{where}.auto_enable 必须是布尔值：{auto_enable!r}", field_name=f"{where}.auto_enable"
            )
        if not isinstance(depends_on_app, bool):
            raise _fail_plugin_package(
                f"{where}.depends_on_app 必须是布尔值：{depends_on_app!r}",
                field_name=f"{where}.depends_on_app",
            )
        result.append(
            BundlePluginDecl(
                path=path_rel,
                manifest=manifest_rel,
                auto_enable=auto_enable,
                depends_on_app=depends_on_app,
            )
        )
    return tuple(result)


def parse_manifest_text(
    root: Path, text: str, *, path: Path | None = None
) -> BundleManifest:
    """解析一份 apphub.yaml 文本；任何结构错误都抛 CODE_DEPLOY_MANIFEST。"""
    base = Path(root).resolve()
    try:
        raw = load_yaml(text)
    # 插件 import 白名单不含 PyYAML，直接捕获解析异常；效果等同原先的 yaml.YAMLError。
    except Exception as exc:
        raise _fail(f"清单 YAML 解析失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise _fail("清单必须是映射（键值对）")

    schema_raw = raw.get("schemaVersion")
    if isinstance(schema_raw, bool) or schema_raw is None:
        raise _fail("缺少或非法的 schemaVersion", field_name="schemaVersion")
    try:
        schema_version = int(schema_raw)
    except (TypeError, ValueError) as exc:
        raise _fail(f"schemaVersion 必须是整数：{schema_raw!r}", field_name="schemaVersion") from exc
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise _fail(
            f"不支持的 schemaVersion：{schema_version}（目前仅支持 {SUPPORTED_SCHEMA_VERSION}）",
            field_name="schemaVersion",
        )

    app_id = str(raw.get("appId") or "").strip()
    if not app_id:
        raise _fail("缺少 appId", field_name="appId")
    if not _valid_identifier(app_id):
        raise _fail(
            f"appId 非法（不能含空白/路径分隔符且长度不超过 64）：{app_id}",
            field_name="appId",
        )

    version_raw = raw.get("version")
    version = "" if version_raw is None else str(version_raw).strip()
    if not version:
        raise _fail("缺少 version", field_name="version")

    entry_rel = ""
    entry_raw = raw.get("entry")
    if entry_raw is not None and str(entry_raw).strip():
        entry_rel, _entry_path = _resolve_inside(base, entry_raw, field_name="entry")

    # `plugins` 是 schemaVersion=1 的可选扩展键：声明错误用 6033，不混用 6021。
    plugins = _parse_plugin_decls(base, raw.get("plugins"))

    services_raw = raw.get("services")
    if services_raw is None:
        # 新版：有非空 plugins 且缺 services 键时按 [] 处理（服务清单可为空）。
        # 老包（无 plugins）缺 services 仍按旧口径 6021，避免普通包校验被悄悄放宽。
        if not plugins:
            raise _fail("services 必须是列表（不能缺失）", field_name="services")
        services_raw = []
    if not isinstance(services_raw, list):
        raise _fail("services 必须是列表", field_name="services")
    services: list[BundleService] = []
    seen: set[str] = set()
    for index, item in enumerate(services_raw, start=1):
        service = _parse_service(base, item, index)
        if service.id in seen:
            raise _fail(f"services[].id 重复：{service.id}", field_name="services")
        seen.add(service.id)
        services.append(service)

    manifest = BundleManifest(
        schema_version=schema_version,
        app_id=app_id,
        version=version,
        entry=entry_rel,
        services=tuple(services),
        root=base,
        plugins=plugins,
        path=Path(path) if path is not None else None,
    )
    return BundleManifest(
        schema_version=manifest.schema_version,
        app_id=manifest.app_id,
        version=manifest.version,
        entry=manifest.entry,
        services=manifest.services,
        root=manifest.root,
        plugins=manifest.plugins,
        path=manifest.path,
        fingerprint=_fingerprint_of(manifest.to_definition()),
    )


def manifest_files(root: Path) -> tuple[Path | None, Path | None]:
    base = Path(root)
    yaml_path = base / MANIFEST_YAML
    yml_path = base / MANIFEST_YML
    return (
        yaml_path if yaml_path.is_file() else None,
        yml_path if yml_path.is_file() else None,
    )


def find_manifest_path(root: Path) -> Path | None:
    """返回包根清单路径；两者并存视为冲突（抛 CODE_DEPLOY_MANIFEST）。"""
    yaml_path, yml_path = manifest_files(root)
    if yaml_path is not None and yml_path is not None:
        raise _fail(
            "包根同时存在 apphub.yaml 与 apphub.yml，无法确定使用哪一份（请只保留一份）"
        )
    return yaml_path or yml_path


def load_bundle_manifest(root: Path) -> BundleManifest | None:
    """读取包根清单；普通包（没有清单）返回 None，清单非法抛 CODE_DEPLOY_MANIFEST。"""
    base = Path(root).resolve()
    path = find_manifest_path(base)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _fail(f"清单读取失败：{path}（{exc}）") from exc
    return parse_manifest_text(base, text, path=path)
