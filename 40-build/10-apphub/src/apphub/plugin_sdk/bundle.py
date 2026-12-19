"""应用包内插件声明识别（计划 §5.2 严格防误判规则）。

`apphub-apps` 插件与壳的 `PluginPackageBridge` 共用这一份实现，防止两边口径漂移：
1. `apphub.yaml` / `apphub.yml` 优先：其 `plugins` 列表显式声明插件（路径越界/结构错误报 6033，
   yaml 本身语法错误或两文件并存仍报 6021，沿用旧 API 口径）；
2. 无 yaml 时只看包根 `manifest.json`：必须带 `"format": "apphub-plugin"` 硬标记才视为
   包根即插件目录；没有该标记的普通软件 `manifest.json` 一律忽略；
3. 只在安装/解压根目录第一层判断，不递归扫子目录。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from apphub.application.pluginhost.manifest import load_manifest_file, parse_manifest
from apphub.application.pluginhost.model import PluginManifest
from apphub.application.shared.errors import (
    CODE_DEPLOY_MANIFEST,
    CODE_PLUGIN_PACKAGE,
    AppError,
)
from apphub.yaml_compat import load_yaml

_PLUGIN_DECL_KEYS = {"path", "manifest", "auto_enable", "depends_on_app"}


@dataclass(frozen=True)
class BundlePluginSpec:
    """应用包内一个待部署插件的只读描述。"""

    id: str
    version: str
    dir_name: str
    source_dir: Path
    relative_path: str
    manifest: PluginManifest
    auto_enable: bool = True
    depends_on_app: bool = True
    via: str = "yaml"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "version": self.version,
            "dir_name": self.dir_name,
            "relative_path": self.relative_path,
            "auto_enable": self.auto_enable,
            "depends_on_app": self.depends_on_app,
            "via": self.via,
            "name": self.manifest.name,
            "apiVersion": self.manifest.api_version,
            "activation": self.manifest.activation,
            "permissions": list(self.manifest.permissions),
            "entries": dict(self.manifest.entries),
        }


def _safe_relative(root: Path, rel: str, where: str) -> Path:
    text = str(rel or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or ":" in text.split("/")[0] or "\x00" in text:
        raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 路径非法（不许绝对路径/盘符）：{rel!r}", field=where)
    parts = text.split("/")
    if any(part in ("", "..") for part in parts):
        raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 路径不许包含 .. 或空段：{rel!r}", field=where)
    candidate = (root / text).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 路径越出应用包根目录：{rel}", field=where) from exc
    return candidate


def _load_yaml_document(root: Path) -> dict | None:
    yaml_path = root / "apphub.yaml"
    yml_path = root / "apphub.yml"
    if yaml_path.is_file() and yml_path.is_file():
        raise AppError(
            CODE_DEPLOY_MANIFEST,
            "apphub.yaml 与 apphub.yml 同时存在，无法判断以哪份为准",
            field="apphub.yaml",
        )
    chosen = yaml_path if yaml_path.is_file() else (yml_path if yml_path.is_file() else None)
    if chosen is None:
        return None
    try:
        raw = load_yaml(chosen.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - yaml 语法错误统一按旧口径 6021
        raise AppError(CODE_DEPLOY_MANIFEST, f"{chosen.name} 无法解析：{exc}", field=chosen.name) from exc
    if not isinstance(raw, dict):
        raise AppError(CODE_DEPLOY_MANIFEST, f"{chosen.name} 根必须是 YAML 映射", field=chosen.name)
    return raw


def _plugin_from_dir(root: Path, source_dir: Path, where: str) -> PluginManifest:
    manifest_path = source_dir / "manifest.json"
    if not manifest_path.is_file():
        raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 指向的目录缺少 manifest.json", field="plugins")
    try:
        return load_manifest_file(manifest_path, dir_name="", check_entry_files=True)
    except AppError as exc:
        raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 的插件清单非法：{exc.message}", field="plugins") from exc


def _parse_yaml_plugins(root: Path, raw: dict) -> list[BundlePluginSpec]:
    declared = raw.get("plugins")
    if declared is None:
        return []
    if not isinstance(declared, list):
        raise AppError(CODE_PLUGIN_PACKAGE, "apphub.yaml 的 plugins 必须是列表", field="plugins")
    specs: list[BundlePluginSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(declared):
        where = f"plugins[{index}]"
        if not isinstance(item, dict):
            raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 必须是对象", field=where)
        unknown = set(item) - _PLUGIN_DECL_KEYS
        if unknown:
            raise AppError(
                CODE_PLUGIN_PACKAGE,
                f"{where} 含未知键：{sorted(unknown)}",
                field=where,
            )
        has_path = "path" in item and item.get("path") not in (None, "")
        has_manifest = "manifest" in item and item.get("manifest") not in (None, "")
        if has_path == has_manifest:
            raise AppError(
                CODE_PLUGIN_PACKAGE,
                f"{where} 必须且只能给 path 或 manifest 之一",
                field=where,
            )
        auto_enable = item.get("auto_enable", True)
        depends_on_app = item.get("depends_on_app", True)
        if not isinstance(auto_enable, bool) or not isinstance(depends_on_app, bool):
            raise AppError(CODE_PLUGIN_PACKAGE, f"{where} 的 auto_enable/depends_on_app 必须是布尔值", field=where)
        if has_manifest:
            manifest_file = _safe_relative(root, str(item["manifest"]), f"{where}.manifest")
            if not manifest_file.is_file():
                raise AppError(CODE_PLUGIN_PACKAGE, f"{where}.manifest 指向的文件不存在：{item['manifest']}", field=where)
            source_dir = manifest_file.parent
            manifest = _plugin_from_dir(root, source_dir, where)
        else:
            source_dir = _safe_relative(root, str(item["path"]), f"{where}.path")
            if not source_dir.is_dir():
                raise AppError(CODE_PLUGIN_PACKAGE, f"{where}.path 指向的目录不存在：{item['path']}", field=where)
            manifest = _plugin_from_dir(root, source_dir, where)
        if manifest.id in seen:
            raise AppError(CODE_PLUGIN_PACKAGE, f"同一应用包内重复声明插件 {manifest.id}", field=where)
        seen.add(manifest.id)
        try:
            rel = source_dir.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = ""
        specs.append(
            BundlePluginSpec(
                id=manifest.id,
                version=manifest.version,
                dir_name=manifest.dir_name,
                source_dir=source_dir.resolve(),
                relative_path=rel,
                manifest=manifest,
                auto_enable=auto_enable,
                depends_on_app=depends_on_app,
                via="yaml",
            )
        )
    return specs


def _root_manifest_spec(root: Path) -> BundlePluginSpec | None:
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("format") != "apphub-plugin":
        # 没有硬标记的普通软件 manifest.json 一律当普通文件忽略，绝不误判为插件
        return None
    try:
        manifest = parse_manifest(raw, dir_name="", package_dir=root, check_entry_files=True)
    except AppError as exc:
        raise AppError(CODE_PLUGIN_PACKAGE, f"包根插件清单非法：{exc.message}", field="manifest.json") from exc
    return BundlePluginSpec(
        id=manifest.id,
        version=manifest.version,
        dir_name=manifest.dir_name,
        source_dir=root.resolve(),
        relative_path="",
        manifest=manifest,
        auto_enable=True,
        depends_on_app=True,
        via="root_manifest",
    )


def detect_plugin_bundles(root: Path) -> dict:
    """识别安装根第一层的插件声明；返回 `{source, plugins: [BundlePluginSpec...]}`。"""
    base = Path(root)
    if not base.is_dir():
        return {"source": "none", "plugins": []}
    yaml_doc = _load_yaml_document(base)
    if yaml_doc is not None:
        specs = _parse_yaml_plugins(base, yaml_doc)
        if specs:
            return {"source": "yaml", "plugins": specs}
        # yaml 里没声明 plugins：仍允许包根硬标记兜底（例如混合包）
    root_spec = _root_manifest_spec(base)
    if root_spec is not None:
        return {"source": "root_manifest", "plugins": [root_spec]}
    return {"source": "none", "plugins": []}


__all__ = ["BundlePluginSpec", "detect_plugin_bundles"]
