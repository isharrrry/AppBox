"""本地应用（P3）：导入、入口/版本探测、打开、版本切换与旧 AppBox 导入。

所有文件操作都围绕 `AppPaths` 的托管目录展开；引用型安装永远不改动原文件。
旧 AppBox 配置解析只读原文件，先预览、确认后才登记到 apphub 自己的数据库。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from apphub_apps_lib.apps import bundle_util as bundle_io
from apphub_apps_lib.apps.model import app_view, install_view, parse_args
from apphub_apps_lib.apps.storage import AppsStore
from apphub.application.shared.errors import (
    CODE_APP_INVALID,
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    AppError,
)
from apphub.plugin_sdk import load_yaml

_START_SCRIPTS = {
    ".exe": "exe",
    ".com": "exe",
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".jar": "java",
    ".lnk": "file",
    ".url": "url",
    ".bat": "file",
    ".cmd": "file",
    ".ps1": "file",
    ".sh": "shell",
}


def _is_posix() -> bool:
    return os.name != "nt"


def _is_windows() -> bool:
    # 单独抽一个判断，测试里可以只替换平台分支而不改全局 os.name（改 os.name 会让
    # pathlib.Path 在 POSIX 上误选 WindowsPath，反而把 Linux 测试环境弄坏）。
    return os.name == "nt"


def _ci_get(mapping: Any, *names: str, default: Any = "") -> Any:
    if not isinstance(mapping, dict):
        return default
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    raise AppError(CODE_BAD_REQUEST, "args 必须是字符串列表", field="args")


class AppService:
    """应用用例入口；构造约定：`AppService(store, paths)`。"""

    def __init__(
        self,
        store,
        paths,
        *,
        max_upload_bytes: int = 512 * 1024 * 1024,
        plugin_bridge=None,
    ) -> None:
        self._store = store
        self._paths = paths
        self._paths.ensure()
        self._apps = AppsStore(store)
        self.max_upload_bytes = int(max_upload_bytes)
        # P7 预留：应用包 → 插件部署桥（默认 None；P7 接线后再补完整策略）。
        self._plugin_bridge = plugin_bridge
        # 版本根部署配置缓存：目录 -> (清单文件签名, (has_bundle, service_ids))。
        # 与 ServiceStore 同款签名缓存：清单未变时不重复读/解析 YAML。
        self._bundle_cache: dict[str, tuple[tuple, tuple[bool, tuple[str, ...]]]] = {}

    def _bridge_call(self, method: str, *args, **kwargs):
        """调用 P7 插件包桥（可选）；桥异常不打断应用主流程。"""
        bridge = self._plugin_bridge
        fn = getattr(bridge, method, None) if bridge is not None else None
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 - 桥是旁路能力，不能拦住导入/切版本
            return None

    # ------------------------------------------------------------- 查询

    def list_apps(self, q: str = "", category: str = "", sort: str = "recent") -> dict:
        apps = []
        categories: set[str] = set()
        keyword = str(q or "").strip().lower()
        wanted_category = str(category or "").strip()
        for row in self._apps.list_apps():
            row_category = str(row.get("category") or "")
            if row_category:
                categories.add(row_category)
            if wanted_category and row_category != wanted_category:
                continue
            if keyword:
                haystack = " ".join(
                    str(row.get(key) or "")
                    for key in ("id", "external_id", "name", "category", "description")
                ).lower()
                if keyword not in haystack:
                    continue
            apps.append(self._view_for_row(row))
        sort_key = str(sort or "recent").strip().lower()
        if sort_key not in ("recent", "installed_desc", "installed_asc", "category", "name"):
            sort_key = "recent"
        if sort_key == "recent":
            # 用过的应用按最近使用时间倒序；从未使用过的排在其后，按安装时间倒序兜底。
            apps.sort(
                key=lambda item: (
                    1 if float(item.get("last_used_at") or 0.0) > 0 else 0,
                    float(item.get("last_used_at") or 0.0),
                    float(item.get("installed_at") or 0.0),
                    str(item.get("id") or ""),
                ),
                reverse=True,
            )
        elif sort_key == "installed_desc":
            apps.sort(
                key=lambda item: (
                    float(item.get("installed_at") or 0.0),
                    str(item.get("name") or "").casefold(),
                    str(item.get("id") or ""),
                ),
                reverse=True,
            )
        elif sort_key == "installed_asc":
            apps.sort(
                key=lambda item: (
                    float(item.get("installed_at") or 0.0),
                    str(item.get("name") or "").casefold(),
                    str(item.get("id") or ""),
                )
            )
        elif sort_key == "category":
            apps.sort(
                key=lambda item: (
                    not bool(str(item.get("category") or "").strip()),
                    str(item.get("category") or "").strip().casefold(),
                    str(item.get("name") or "").casefold(),
                    str(item.get("id") or ""),
                )
            )
        else:  # name
            apps.sort(
                key=lambda item: (
                    str(item.get("name") or "").strip().casefold(),
                    str(item.get("id") or ""),
                )
            )
        return {"apps": apps, "categories": sorted(categories)}

    def get_app(self, app_id: str) -> dict:
        row = self._apps.get_app(str(app_id))
        if row is None:
            raise AppError(CODE_APP_NOT_FOUND, f"应用不存在：{app_id}", field="app_id")
        return self._view_for_row(row)

    def _view_for_row(self, app_row: dict) -> dict:
        app_id = str(app_row["id"])
        installs = self._apps.list_installs(app_id)
        active_id = self._apps.get_active_install_id(app_id)
        if not active_id and installs:
            active_id = str(installs[0]["id"])
        install_bundles: dict[str, tuple[bool, list[str]]] = {}
        for row in installs:
            install_bundles[str(row.get("id") or "")] = self._bundle_info_for_install(row)
        has_bundle, bundle_services = install_bundles.get(
            str(active_id or ""), (False, [])
        )
        return app_view(
            app_row,
            installs,
            active_install_id=active_id,
            has_bundle=has_bundle,
            bundle_services=bundle_services,
            install_bundles=install_bundles,
        )

    @staticmethod
    def _bundle_signature(root: Path) -> tuple:
        """两份包根清单的 (mtime_ns, size) 签名；任一变化都触发重新解析。"""
        signature: list[tuple[str, int | None, int | None]] = []
        for name in bundle_io.BUNDLE_MANIFEST_NAMES:
            try:
                stat = (root / name).stat()
                signature.append((name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                signature.append((name, None, None))
        return tuple(signature)

    def _bundle_info_for_install(self, install_row: dict) -> tuple[bool, list[str]]:
        """按单个安装版本根目录识别部署配置，返回 (has_bundle, service_ids)。

        - 清单不存在、没有有效服务、冲突或异常 YAML 都返回 (False, [])，
          单个版本的坏配置不能让整个列表失败；
        - 只有清单里至少有一个带非空 id 的服务才算 has_bundle；
        - 按清单文件签名缓存，列表反复刷新时没改文件就不重复读全量 YAML。
        """
        raw_path = str(install_row.get("install_path") or "").strip()
        if not raw_path:
            return False, []
        root = Path(raw_path)
        try:
            if not root.is_dir():
                return False, []
            signature = self._bundle_signature(root)
        except OSError:
            return False, []
        cache_key = str(root)
        cached = self._bundle_cache.get(cache_key)
        if cached is not None and cached[0] == signature:
            has_bundle, services = cached[1]
            return has_bundle, list(services)
        try:
            manifest = bundle_io.read_bundle_manifest(root)
        except Exception:  # noqa: BLE001 - 单个版本配置异常不能让整个列表失败
            manifest = {"present": False, "services": []}
        service_ids = tuple(
            str(item.get("id") or "").strip()
            for item in (manifest.get("services") or [])
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        )
        has_bundle = bool(manifest.get("present") and service_ids)
        if not has_bundle:
            service_ids = ()
        if len(self._bundle_cache) >= 1024 and cache_key not in self._bundle_cache:
            self._bundle_cache.pop(next(iter(self._bundle_cache)), None)
        self._bundle_cache[cache_key] = (signature, (has_bundle, service_ids))
        return has_bundle, list(service_ids)

    # ------------------------------------------------------------- 导入

    @staticmethod
    def slug_app_id(text: str) -> str:
        raw = str(text or "").strip()
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._").lower()
        if not cleaned:
            cleaned = "app-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        return cleaned[:64]

    @staticmethod
    def catalog_app_id(source_id: str, app_key: str) -> str:
        """仓库安装的稳定应用 ID：按“来源 + 外部标识”区分，避免同名跨源覆盖。"""
        sid = str(source_id or "").strip()
        key = str(app_key or "").strip()
        if sid:
            return AppService.slug_app_id(f"{sid}-{key}")
        return AppService.slug_app_id(key)

    def import_app(self, payload: dict) -> dict:
        """导入本机文件/目录/exe/lnk/url/zip。"""
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "导入参数必须是对象", field="import")
        try:
            return self._import_impl(payload)
        except ValueError as exc:
            raise AppError(CODE_APP_INVALID, str(exc), field="path") from exc

    def _import_impl(
        self,
        payload: dict,
        *,
        app_id_override: str = "",
        source_id: str = "",
        external_id: str = "",
        source_url: str = "",
    ) -> dict:
        raw_path = str(payload.get("path") or "").strip().strip('"').strip("'")
        if not raw_path:
            raise AppError(CODE_BAD_REQUEST, "path 不能为空", field="path")
        source_path = Path(raw_path).expanduser()
        if not source_path.exists():
            raise AppError(CODE_APP_INVALID, f"路径不存在：{raw_path}", field="path")
        try:
            source_path = source_path.resolve()
        except OSError:
            pass

        kind = str(payload.get("kind") or "reference").strip().lower()
        if kind not in ("reference", "copy"):
            raise AppError(CODE_BAD_REQUEST, f"不支持的导入方式：{kind}", field="kind")
        is_zip = source_path.is_file() and source_path.suffix.lower() == ".zip"
        managed = is_zip or kind == "copy"
        args = _normalize_args(payload.get("args"))

        staging_root: Path | None = None
        try:
            if is_zip:
                staging_root = self._paths.staging / f"import-{uuid.uuid4().hex}"
                payload_dir = staging_root / "payload"
                try:
                    bundle_io.safe_extract_zip(source_path, payload_dir)
                except ValueError as exc:
                    raise AppError(CODE_APP_INVALID, f"应用包解压失败：{exc}", field="path") from exc
                preferred = str(payload.get("entry") or "").strip()
                entry = bundle_io.detect_entry_in_dir(payload_dir, preferred=preferred)
                name = str(payload.get("name") or "").strip() or self._zip_base_name(source_path)
                version = str(payload.get("version") or "").strip() or self._detect_version(
                    payload_dir, entry
                )
                app_id = app_id_override or self.slug_app_id(name)
                target_dir = self._managed_target_dir(app_id, version)
                self._replace_directory(payload_dir, target_dir)
                install_path = str(target_dir)
                install_entry = entry
                digest = bundle_io.sha256_file(source_path)
                size_bytes = source_path.stat().st_size
                manifest_json = json.dumps(
                    bundle_io.build_file_manifest(target_dir), ensure_ascii=False
                )
                install_kind = "managed"
                risk = "verified"
            elif source_path.is_dir():
                entry = bundle_io.detect_entry_in_dir(
                    source_path, preferred=str(payload.get("entry") or "").strip()
                )
                name = str(payload.get("name") or "").strip() or source_path.name
                version = str(payload.get("version") or "").strip() or self._detect_version(
                    source_path, entry
                )
                app_id = app_id_override or self.slug_app_id(name)
                if kind == "copy":
                    target_dir = self._managed_target_dir(app_id, version)
                    staging_root = self._paths.staging / f"copy-{uuid.uuid4().hex}"
                    staging_payload = staging_root / "payload"
                    try:
                        shutil.copytree(source_path, staging_payload)
                    except OSError as exc:
                        raise AppError(CODE_APP_INVALID, f"复制目录失败：{exc}", field="path") from exc
                    self._replace_directory(staging_payload, target_dir)
                    install_path = str(target_dir)
                    manifest_json = json.dumps(
                        bundle_io.build_file_manifest(target_dir), ensure_ascii=False
                    )
                    digest = ""
                    size_bytes = bundle_io.directory_size_bytes(target_dir)
                    install_kind = "managed"
                    risk = "verified"
                else:
                    install_path = str(source_path)
                    manifest_json = ""
                    digest = ""
                    size_bytes = bundle_io.directory_size_bytes(source_path)
                    install_kind = "reference"
                    risk = "reference"
                install_entry = entry
            else:
                # 单文件：exe / lnk / url / 普通文件
                name = str(payload.get("name") or "").strip() or self._file_base_name(
                    source_path
                )
                version = str(payload.get("version") or "").strip() or self._detect_version(
                    source_path, source_path.name
                )
                app_id = app_id_override or self.slug_app_id(name)
                install_entry = str(payload.get("entry") or "").strip() or source_path.name
                if kind == "copy":
                    target_dir = self._managed_target_dir(app_id, version)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    dest = target_dir / bundle_io.sanitize_filename(source_path.name)
                    try:
                        shutil.copy2(source_path, dest)
                    except OSError as exc:
                        raise AppError(CODE_APP_INVALID, f"复制文件失败：{exc}", field="path") from exc
                    install_path = str(target_dir)
                    install_entry = dest.name
                    digest = bundle_io.sha256_file(dest)
                    size_bytes = dest.stat().st_size
                    manifest_json = json.dumps(
                        [{"path": dest.name, "size": size_bytes}], ensure_ascii=False
                    )
                    install_kind = "managed"
                    risk = "verified"
                else:
                    install_path = str(source_path)
                    digest = bundle_io.sha256_file(source_path)
                    size_bytes = source_path.stat().st_size
                    manifest_json = ""
                    install_kind = "reference"
                    risk = "reference"

            category = str(payload.get("category") or "").strip()
            description = str(payload.get("description") or "").strip()
            icon = str(payload.get("icon") or "").strip()
            explicit_name = str(payload.get("name") or "").strip()

            now = time.time()
            app_row = self._apps.get_app(app_id)
            created_app = app_row is None
            if app_row is None:
                app_row = {
                    "id": app_id,
                    "external_id": external_id,
                    "source_id": source_id,
                    "name": name,
                    "category": category,
                    "description": description,
                    "icon": icon,
                    "created_at": now,
                    "updated_at": now,
                }
                self._apps.insert_app(app_row)
            else:
                updates: dict[str, Any] = {}
                if explicit_name and explicit_name != app_row.get("name"):
                    updates["name"] = explicit_name
                if category:
                    updates["category"] = category
                if description:
                    updates["description"] = description
                if icon:
                    updates["icon"] = icon
                if not app_row.get("external_id") and external_id:
                    updates["external_id"] = external_id
                if not app_row.get("source_id") and source_id:
                    updates["source_id"] = source_id
                if updates:
                    self._apps.update_app(app_id, **updates)
                    app_row = self._apps.get_app(app_id) or app_row

            existing_install = self._apps.find_install(
                app_id=app_id, version=version, source_id=source_id
            )
            created_install = existing_install is None
            install_id = (
                str(existing_install["id"])
                if existing_install is not None
                else uuid.uuid4().hex[:16]
            )
            install_row = {
                "id": install_id,
                "app_id": app_id,
                "version": version,
                "name": name,
                "kind": install_kind,
                "install_path": install_path,
                "entry": install_entry,
                "args_json": json.dumps(args, ensure_ascii=False),
                "category": category or str(app_row.get("category") or ""),
                "description": description or str(app_row.get("description") or ""),
                "icon": icon or str(app_row.get("icon") or ""),
                "source_id": source_id,
                "source_url": source_url,
                "digest": digest,
                "size_bytes": int(size_bytes),
                "risk": risk,
                "manifest_json": manifest_json,
                "created_at": existing_install["created_at"] if existing_install else now,
                "updated_at": now,
            }
            if existing_install is None:
                self._apps.insert_install(install_row)
            else:
                self._apps.update_install(
                    install_id,
                    version=version,
                    name=name,
                    kind=install_kind,
                    install_path=install_path,
                    entry=install_entry,
                    args_json=install_row["args_json"],
                    category=install_row["category"],
                    description=install_row["description"],
                    icon=install_row["icon"],
                    source_id=source_id,
                    source_url=source_url,
                    digest=digest,
                    size_bytes=int(size_bytes),
                    risk=risk,
                    manifest_json=manifest_json,
                )
            self._apps.set_active_install(app_id, install_id)

            has_bundle, bundle_services = self._bundle_info_for_install(install_row)
            refreshed = self.get_app(app_id)
            install_row["created_at"] = install_row["created_at"]
            # 导入会默认激活新安装版本：通知插件包桥（P7 接实际部署策略）。
            self._bridge_call("on_version_activated", app_id, install_id)
            return {
                "app": refreshed,
                "install": install_view(
                    install_row,
                    active=True,
                    has_bundle=has_bundle,
                    bundle_services=bundle_services,
                ),
                "created": bool(created_app or created_install),
                "bundle": {
                    "present": has_bundle,
                    "services": bundle_services,
                },
            }
        finally:
            if staging_root is not None and staging_root.exists():
                bundle_io.remove_path_quiet(staging_root)

    def _managed_target_dir(self, app_id: str, version: str) -> Path:
        """托管安装目标：`data/apps/<app_id>/<version>`，并校验不越出 apps 根。"""
        safe_app = self.slug_app_id(app_id)
        safe_version = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(version or "0.1")).strip() or "0.1"
        root = self._paths.apps.resolve()
        target = (root / safe_app / safe_version).resolve()
        if target != root and root not in target.parents:
            raise AppError(CODE_APP_INVALID, f"安装目录越界：{target}", field="path")
        return target

    def managed_target_dir(self, app_id: str, version: str) -> Path:
        """对外暴露托管安装目录解析（传输安装复用同一规则与越界校验）。"""
        return self._managed_target_dir(app_id, version)

    def _replace_directory(self, source_dir: Path, target_dir: Path) -> None:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        if target_dir.exists() and not bundle_io.remove_path_quiet(target_dir):
            raise AppError(CODE_APP_INVALID, f"无法替换已有安装目录：{target_dir}", field="path")
        try:
            shutil.move(str(source_dir), str(target_dir))
        except OSError as exc:
            raise AppError(CODE_APP_INVALID, f"写入安装目录失败：{exc}", field="path") from exc

    @staticmethod
    def _zip_base_name(path: Path) -> str:
        stem = path.stem
        return stem or path.name

    @staticmethod
    def _file_base_name(path: Path) -> str:
        stem = path.stem
        if stem.endswith(" - 快捷方式"):
            stem = stem[: -len(" - 快捷方式")]
        return stem or path.name

    @staticmethod
    def _detect_version(root: Path, entry: str) -> str:
        """优先读入口 exe 的文件版本；读不到按旧 AppBox 规则生成时间版本。"""
        if entry:
            entry_path = root / Path(*str(entry).replace("\\", "/").split("/"))
            if entry_path.is_file() and entry_path.suffix.lower() == ".exe":
                version = bundle_io.read_exe_version(entry_path)
                if version:
                    return version
        if root.is_file() and root.suffix.lower() == ".exe":
            version = bundle_io.read_exe_version(root)
            if version:
                return version
        return bundle_io.fallback_timestamp_version()

    # ------------------------------------------------------------- 上传

    def save_upload(self, filename: str, data: bytes) -> dict:
        if len(data) > self.max_upload_bytes:
            raise AppError(
                CODE_APP_INVALID,
                f"上传文件超过上限（{self.max_upload_bytes // (1024 * 1024)} MB）：{len(data)} 字节",
                field="file",
            )
        safe_name = bundle_io.sanitize_filename(filename or "upload.bin", fallback="upload.bin")
        folder = self._paths.uploads / uuid.uuid4().hex
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / safe_name
        try:
            target.write_bytes(data)
        except OSError as exc:
            raise AppError(CODE_BAD_REQUEST, f"保存上传文件失败：{exc}", field="file") from exc
        return {"path": str(target), "filename": safe_name, "size": len(data)}

    # ------------------------------------------------------------- 旧 AppBox 导入

    def _resolve_appbox_config_path(self, config_path: str = "") -> Path:
        if str(config_path or "").strip():
            return Path(str(config_path).strip()).expanduser()
        candidates = [
            Path.cwd() / "ConfigAppBox.yml",
            Path.cwd() / "ConfigAppBox.yaml",
            Path.cwd().parent / "ConfigAppBox.yml",
            self._paths.root.parent / "ConfigAppBox.yml",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[0]

    def appbox_preview(self, config_path: str = "") -> dict:
        """只读解析旧 AppBox 配置；不改动任何原文件、不写数据库。"""
        config_file = self._resolve_appbox_config_path(config_path)
        if not config_file.is_file():
            return {
                "found": False,
                "config_path": str(config_file),
                "items": [],
                "skipped": [],
            }
        try:
            raw = load_yaml(config_file.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return {
                "found": True,
                "config_path": str(config_file),
                "items": [],
                "skipped": [f"ConfigAppBox.yml 解析失败：{exc}"],
            }
        if not isinstance(raw, dict):
            return {
                "found": True,
                "config_path": str(config_file),
                "items": [],
                "skipped": ["ConfigAppBox.yml 顶层必须是映射"],
            }
        workspace_block = _ci_get(raw, "ConfigWorkSpaceDir", "config_workspace_dir", default=raw)
        local_uris = _ci_get(workspace_block, "LocalURIs", "local_uris", default=[]) or []
        remote_uris = _ci_get(workspace_block, "RemoteURIs", "remote_uris", default=[]) or []
        if not isinstance(local_uris, list):
            local_uris = [local_uris]
        if not isinstance(remote_uris, list):
            remote_uris = [remote_uris]

        items: list[dict] = []
        skipped: list[str] = []
        seen: dict[tuple[str, str], str] = {}
        for uri_value, is_remote in [
            *[(item, False) for item in local_uris],
            *[(item, True) for item in remote_uris],
        ]:
            uri_text = str(uri_value or "").strip()
            if not uri_text:
                continue
            if uri_text.lower().startswith(("http://", "https://")):
                skipped.append(f"远程工作区不在本地预览中读取：{uri_text}")
                continue
            workspace = Path(uri_text).expanduser()
            if not workspace.is_absolute():
                workspace = (config_file.parent / workspace).resolve()
            else:
                workspace = workspace.resolve()
            if not workspace.is_dir():
                skipped.append(f"工作区不存在：{uri_text}")
                continue
            list_file = None
            for name in ("ConfigAppList.yml", "ConfigAppList.yaml"):
                candidate = workspace / name
                if candidate.is_file():
                    list_file = candidate
                    break
            if list_file is None:
                skipped.append(f"工作区缺少 ConfigAppList.yml：{workspace}")
                continue
            try:
                list_raw = load_yaml(list_file.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                skipped.append(f"{list_file.name} 解析失败：{exc}")
                continue
            if isinstance(list_raw, list):
                entries = list_raw
            elif isinstance(list_raw, dict):
                entries = _ci_get(list_raw, "AppList", "applist", "apps", default=[]) or []
            else:
                entries = []
            if not isinstance(entries, list):
                skipped.append(f"{list_file.name} 的 AppList 不是列表")
                continue
            for entry in entries:
                result = self._appbox_item(
                    entry, workspace, seen, is_remote=is_remote
                )
                if result is None:
                    continue
                kind, payload = result
                if kind == "skip":
                    skipped.append(str(payload))
                elif kind == "item":
                    items.append(payload)

        return {
            "found": True,
            "config_path": str(config_file),
            "items": items,
            "skipped": skipped,
        }

    def _appbox_item(
        self,
        entry: Any,
        workspace: Path,
        seen: dict[tuple[str, str], str],
        *,
        is_remote: bool,
    ) -> tuple[str, Any] | None:
        if not isinstance(entry, dict):
            return ("skip", "AppItem 不是映射，已跳过")
        uri = str(_ci_get(entry, "Uri", "uri", default="") or "").strip()
        name = str(_ci_get(entry, "Name", "name", default="") or "").strip()
        version = str(_ci_get(entry, "Version", "version", default="") or "").strip() or "0.1"
        init_file = str(_ci_get(entry, "InitFile", "init_file", default="") or "").strip()
        item_type = _to_int(_ci_get(entry, "AppItemTypeCode", "item_type", default=0), 0)
        category = str(_ci_get(entry, "Category", "category", default="") or "").strip()
        description = str(_ci_get(entry, "Description", "description", default="") or "").strip()
        icon = str(_ci_get(entry, "IconDept", "IconFile", "icon", default="") or "").strip()
        size_text = str(_ci_get(entry, "Size", "size", default="") or "").strip()
        app_key = uri or name or Path(init_file).stem or "app"
        if not name:
            name = app_key
        app_id = self.slug_app_id(app_key)

        exists = True
        entry_rel = init_file
        size_bytes = 0
        if item_type == 0:  # 应用：目录型
            app_dir = (workspace / uri / version) if uri else (workspace / version)
            if not app_dir.is_dir():
                exists = False
                install_path = str(app_dir)
            else:
                entry_rel = bundle_io.detect_entry_in_dir(app_dir, preferred=init_file)
                install_path = str(app_dir)
                exists = bool(entry_rel) and (
                    app_dir / Path(*entry_rel.replace("\\", "/").split("/"))
                ).is_file()
                size_bytes = bundle_io.directory_size_bytes(app_dir) if exists else 0
            kind = "reference"
            risk = "reference"
        elif item_type == 3:  # 应用包：zip
            package_path = workspace / f"{uri or app_key}_{version}.zip"
            exists = package_path.is_file()
            install_path = str(package_path)
            entry_rel = init_file
            size_bytes = package_path.stat().st_size if exists else 0
            kind = "managed"
            risk = "unverified"
        else:  # 快链 / EXE / 普通文件
            file_path = workspace / init_file if init_file else workspace
            exists = file_path.is_file()
            install_path = str(file_path)
            entry_rel = file_path.name if exists else init_file
            size_bytes = file_path.stat().st_size if exists else 0
            kind = "reference"
            risk = "reference"

        if not exists:
            return ("skip", f"旧条目文件不存在，已跳过：{name} {version}（{install_path}）")

        existing = self._apps.find_install(
            app_id=app_id, version=version, source_id=""
        )
        duplicate = existing is not None
        if not duplicate and (app_id, version) in seen:
            duplicate = True
        seen.setdefault((app_id, version), str(existing["id"]) if existing else "")

        item = {
            "id": str(existing["id"]) if existing else "",
            "app_id": app_id,
            "version": version,
            "name": name,
            "kind": kind,
            "install_path": install_path,
            "entry": entry_rel,
            "args": [],
            "category": category,
            "description": description,
            "icon": icon,
            "source_id": "",
            "source_url": str(workspace),
            "digest": "",
            "size_bytes": int(size_bytes),
            "risk": risk,
            "active": False,
            "created_at": 0.0,
            "duplicate": bool(duplicate),
            "workspace": str(workspace),
            "uri": uri,
            "item_type": item_type,
            "init_file": init_file,
            "size_text": size_text,
            "exists": True,
        }
        return ("item", item)

    def appbox_import(self, config_path: str = "", *, confirm: bool = False) -> dict:
        """导入旧 AppBox 配置；必须先 confirm=true。原文件只读不改。"""
        if not confirm:
            raise AppError(
                CODE_BAD_REQUEST, "导入旧 AppBox 配置需要 confirm=true", field="confirm"
            )
        preview = self.appbox_preview(config_path)
        if not preview["found"]:
            raise AppError(
                CODE_NOT_FOUND,
                f"找不到旧 AppBox 配置文件：{preview['config_path']}",
                field="config_path",
            )
        imported: list[str] = []
        duplicates: list[str] = []
        skipped = list(preview["skipped"])
        seen_ids: dict[tuple[str, str], str] = {}
        for item in preview["items"]:
            key = (str(item["app_id"]), str(item["version"]))
            if key in seen_ids:
                duplicates.append(seen_ids[key])
                continue
            if item.get("duplicate"):
                existing_id = str(item.get("id") or "")
                if existing_id:
                    duplicates.append(existing_id)
                continue
            payload = {
                "path": item["install_path"],
                "kind": "reference" if item["kind"] == "reference" else "copy",
                "name": item["name"],
                "version": item["version"],
                "category": item.get("category") or "",
                "description": item.get("description") or "",
                "icon": item.get("icon") or "",
                "entry": item.get("entry") or "",
                "args": item.get("args") or [],
            }
            try:
                result = self._import_impl(
                    payload,
                    app_id_override=str(item["app_id"]),
                    source_id="",
                    external_id=str(item.get("uri") or item["name"]),
                    source_url=str(item.get("source_url") or ""),
                )
            except AppError as exc:
                skipped.append(f"{item['name']} {item['version']}：{exc.message}")
                continue
            install_id = str(result["install"]["id"])
            imported.append(install_id)
            seen_ids[key] = install_id
        return {"imported": imported, "duplicates": duplicates, "skipped": skipped}

    # ------------------------------------------------------------- 打开/版本/改信息

    def _select_install(self, app_id: str, install_id: str = "") -> tuple[dict, dict]:
        """按 app_id（与可选 install_id）定位应用与安装记录，不改变当前激活版本。"""
        app_row = self._apps.get_app(str(app_id))
        if app_row is None:
            raise AppError(CODE_APP_NOT_FOUND, f"应用不存在：{app_id}", field="app_id")
        installs = self._apps.list_installs(str(app_id))
        chosen = None
        wanted = str(install_id or "").strip()
        if wanted:
            chosen = next((row for row in installs if str(row["id"]) == wanted), None)
            if chosen is None:
                raise AppError(
                    CODE_APP_NOT_FOUND,
                    f"应用 {app_id} 没有安装版本：{install_id}",
                    field="install_id",
                )
        else:
            active = self._apps.get_active_install_id(str(app_id))
            chosen = next((row for row in installs if str(row["id"]) == active), None)
            if chosen is None and installs:
                chosen = installs[0]
        if chosen is None:
            raise AppError(CODE_APP_INVALID, f"应用 {app_id} 没有可打开的安装版本", field="app_id")
        return app_row, chosen

    def open_app(self, app_id: str, install_id: str = "", target: str = "app") -> dict:
        """打开应用，或按 `target` 打开所在目录/包所在目录。

        - `target="app"`（默认）：保持原行为，把该版本设为当前并启动；
        - `target="install_dir"`：打开入口文件所在目录并选中入口（单文件安装选文件本身）；
        - `target="package_dir"`：打开安装包根目录（目录安装为安装目录，单文件安装为其所在目录）。
        目录类操作不改当前激活版本，只读展示，避免顺手切换版本。
        """
        _app_row, chosen = self._select_install(app_id, install_id)
        action = str(target or "app").strip().lower()
        if action in ("", "app", "launch"):
            self._apps.set_active_install(str(app_id), str(chosen["id"]))
            method, opened_path = self._launch(chosen)
            self._apps.mark_app_used(str(app_id))
            return {"opened": True, "method": method, "path": opened_path}
        if action in ("install_dir", "directory", "dir"):
            base = self._existing_install_path(chosen)
            if base.is_file():
                opened = self._reveal_directory(base.parent, select=base)
            else:
                selected: Path | None = None
                entry = str(chosen.get("entry") or "").strip()
                if entry:
                    candidate = (
                        base / Path(*entry.replace("\\", "/").split("/"))
                    ).resolve(strict=False)
                    try:
                        if base.resolve() in candidate.parents and candidate.is_file():
                            selected = candidate
                    except OSError:
                        selected = None
                opened = self._reveal_directory(
                    selected.parent if selected is not None else base,
                    select=selected,
                )
            return {"opened": True, "method": "folder", "path": opened}
        if action in ("package_dir", "package", "package_directory"):
            base = self._existing_install_path(chosen)
            if base.is_file():
                opened = self._reveal_directory(base.parent, select=base)
            else:
                opened = self._reveal_directory(base)
            return {"opened": True, "method": "folder", "path": opened}
        raise AppError(CODE_BAD_REQUEST, f"不支持的打开目标：{target}", field="target")

    @staticmethod
    def _existing_install_path(install_row: dict) -> Path:
        raw = str(install_row.get("install_path") or "").strip()
        if not raw:
            raise AppError(CODE_APP_INVALID, "安装路径为空", field="install_path")
        path = Path(raw)
        if not path.exists():
            raise AppError(CODE_APP_INVALID, f"安装路径已失效：{path}", field="install_path")
        return path

    @staticmethod
    def _reveal_directory(directory: Path, *, select: Path | None = None) -> str:
        """在系统文件管理器中打开目录；Windows 下可在目录中选中指定文件。"""
        try:
            target_dir = directory.resolve(strict=True)
        except OSError as exc:
            raise AppError(CODE_APP_INVALID, f"目录不存在：{directory}", field="install_path") from exc
        if not target_dir.is_dir():
            raise AppError(CODE_APP_INVALID, f"不是目录：{target_dir}", field="install_path")
        chosen: Path | None = None
        if select is not None:
            try:
                candidate = select.resolve(strict=True)
                if candidate.exists():
                    chosen = candidate
            except OSError:
                chosen = None
        try:
            if _is_windows():
                argv = (
                    ["explorer", f"/select,{chosen}"]
                    if chosen is not None
                    else ["explorer", str(target_dir)]
                )
            elif sys.platform == "darwin":
                argv = ["open", str(target_dir)]
            else:
                argv = ["xdg-open", str(target_dir)]
            subprocess.Popen(argv)
        except OSError as exc:
            raise AppError(CODE_APP_INVALID, f"打开目录失败：{exc}", field="install_path") from exc
        return str(target_dir)

    @staticmethod
    def _reserve_unique_target(directory: Path, filename: str) -> Path:
        """以独占方式在目标目录占住一个不重名的文件名（避免并发覆盖）。"""
        safe_name = Path(str(filename or "").replace("\\", "/")).name.strip() or "package"
        stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
        index = 1
        while True:
            name = safe_name if index == 1 else f"{stem}-{index}{suffix}"
            candidate = directory / name
            try:
                with open(candidate, "xb"):
                    pass
                return candidate
            except FileExistsError:
                index += 1

    def copy_package(self, app_id: str, install_id: str = "", dest_dir: str = "") -> dict:
        """把某个安装版本的包复制到指定目录：目录安装打成 zip，单文件安装按原文件复制。"""
        app_row, chosen = self._select_install(app_id, install_id)
        source = self._existing_install_path(chosen)
        raw_dest = str(dest_dir or "").strip().strip('"').strip("'")
        if not raw_dest:
            raise AppError(CODE_BAD_REQUEST, "目标目录不能为空", field="dest_dir")
        if "\x00" in raw_dest:
            raise AppError(CODE_BAD_REQUEST, "目标目录包含非法字符", field="dest_dir")
        destination = Path(raw_dest).expanduser()
        if not destination.is_absolute():
            raise AppError(CODE_BAD_REQUEST, "目标目录必须是绝对路径", field="dest_dir")
        if source.is_dir():
            try:
                source_res = source.resolve()
                dest_res = destination.resolve()
                if dest_res == source_res or source_res in dest_res.parents:
                    raise AppError(
                        CODE_BAD_REQUEST,
                        "目标目录不能位于待复制的包目录内部",
                        field="dest_dir",
                    )
            except (OSError, ValueError):
                pass
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as exc:
            raise AppError(CODE_BAD_REQUEST, f"无法创建目标目录：{exc}", field="dest_dir") from exc
        if not destination.is_dir():
            raise AppError(CODE_BAD_REQUEST, f"目标路径不是目录：{destination}", field="dest_dir")

        base_name = str(
            app_row.get("name") or chosen.get("name") or app_row.get("id") or "app"
        ).strip()
        version = str(chosen.get("version") or "").strip()
        clean_version = version.lstrip("_").strip()
        # 应用名常已带版本（如 demo_3.0.0）：不重复拼一遍，也避免出现双下划线。
        if clean_version and clean_version.lower() not in base_name.lower():
            stem = f"{base_name}_{clean_version}"
        else:
            stem = base_name
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" ._") or "app-package"
        temp_path: Path | None = None
        reserved: Path | None = None
        try:
            if source.is_dir():
                temp_base = destination / f".copy-{uuid.uuid4().hex}"
                temp_path = Path(shutil.make_archive(str(temp_base), "zip", root_dir=str(source)))
                target = self._reserve_unique_target(destination, f"{stem}.zip")
                reserved = target
                os.replace(temp_path, target)
                temp_path = None
                reserved = None
                kind = "zip"
            else:
                filename = re.sub(
                    r'[<>:"/\\|?*\x00-\x1f]+', "_", source.name or f"{stem}{source.suffix}"
                ).strip(" ._") or f"{stem}{source.suffix}"
                temp_path = destination / f".copy-{uuid.uuid4().hex}{source.suffix}"
                shutil.copy2(source, temp_path)
                target = self._reserve_unique_target(destination, filename)
                reserved = target
                os.replace(temp_path, target)
                temp_path = None
                reserved = None
                kind = "file"
        except (OSError, ValueError) as exc:
            raise AppError(CODE_APP_INVALID, f"复制包失败：{exc}", field="dest_dir") from exc
        finally:
            for leftover in (temp_path, reserved):
                if leftover is not None:
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass
        try:
            size_bytes = target.stat().st_size
        except OSError:
            size_bytes = 0
        return {
            "copied": True,
            "path": str(target),
            "filename": target.name,
            "size_bytes": int(size_bytes),
            "kind": kind,
        }

    def _launch(self, install_row: dict) -> tuple[str, str]:
        base = Path(str(install_row.get("install_path") or ""))
        if not str(base).strip() or not base.exists():
            raise AppError(
                CODE_APP_INVALID,
                f"安装路径已失效：{base}",
                field="install_path",
            )
        entry = str(install_row.get("entry") or "").strip()
        if base.is_file():
            target = base
            cwd = base.parent
        else:
            if not entry:
                entry = bundle_io.detect_entry_in_dir(base)
            if not entry:
                raise AppError(
                    CODE_APP_INVALID,
                    f"无法确定启动入口：{install_row.get('install_path')}",
                    field="entry",
                )
            target = (base / Path(*entry.replace("\\", "/").split("/"))).resolve()
            if base.resolve() not in target.parents and target != base.resolve():
                raise AppError(CODE_APP_INVALID, f"入口越出安装目录：{entry}", field="entry")
            cwd = base
        if not target.exists() or not target.is_file():
            raise AppError(CODE_APP_INVALID, f"入口文件不存在：{target}", field="entry")

        suffix = target.suffix.lower()
        args = parse_args(str(install_row.get("args_json") or "[]"))
        kind = _START_SCRIPTS.get(suffix, "file")
        if kind == "file" and bundle_io.is_posix_runnable(target):
            # Linux 常见无扩展 ELF（如 DemoApp）：不能按普通文件交给 xdg-open，直接执行。
            kind = "exe"
        if kind == "url":
            url = self._read_url_shortcut(target)
            if not url:
                raise AppError(CODE_APP_INVALID, f"URL 快捷方式缺少地址：{target}", field="entry")
            webbrowser.open(url)
            return "url", url
        if kind == "shell" and not _is_posix():
            self._open_with_desktop(target)
            return "file", str(target)
        if kind == "file":
            self._open_with_desktop(target)
            return "file", str(target)

        if kind == "shell":
            # POSIX 下直接执行脚本可能缺 shebang/执行位；统一交给 /bin/sh 更可靠。
            argv = ["/bin/sh", str(target), *args]
        elif kind == "python":
            argv = [sys.executable, str(target), *args]
        elif kind == "node":
            argv = ["node", str(target), *args]
        elif kind == "java":
            argv = ["java", "-jar", str(target), *args]
        else:
            # 结构化 argv 启动：不拼 shell 字符串，参数原样传递（支持空格/中文）。
            argv = [str(target), *args]
        try:
            subprocess.Popen(argv, cwd=str(cwd))
        except OSError as exc:
            raise AppError(CODE_APP_INVALID, f"启动应用失败：{exc}", field="entry") from exc
        return "process", str(target)

    @staticmethod
    def _read_url_shortcut(path: Path) -> str:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        for line in text.splitlines():
            if line.strip().lower().startswith("url="):
                return line.split("=", 1)[1].strip()
        return ""

    @staticmethod
    def _open_with_desktop(target: Path) -> None:
        try:
            if _is_windows() and hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif _is_windows():
                subprocess.Popen(["explorer", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except OSError as exc:
            raise AppError(CODE_APP_INVALID, f"打开文件失败：{exc}", field="entry") from exc

    def activate_version(self, app_id: str, install_id: str) -> dict:
        app_row = self._apps.get_app(str(app_id))
        if app_row is None:
            raise AppError(CODE_APP_NOT_FOUND, f"应用不存在：{app_id}", field="app_id")
        install = self._apps.get_install(str(install_id))
        if install is None or str(install.get("app_id")) != str(app_id):
            raise AppError(
                CODE_APP_NOT_FOUND,
                f"应用 {app_id} 没有安装版本：{install_id}",
                field="install_id",
            )
        self._apps.set_active_install(str(app_id), str(install_id))
        self._bridge_call("on_version_activated", str(app_id), str(install_id))
        return self.get_app(str(app_id))

    def patch_app(self, app_id: str, payload: dict) -> dict:
        app_row = self._apps.get_app(str(app_id))
        if app_row is None:
            raise AppError(CODE_APP_NOT_FOUND, f"应用不存在：{app_id}", field="app_id")
        if not isinstance(payload, dict):
            raise AppError(CODE_BAD_REQUEST, "修改内容必须是对象", field="app")
        updates: dict[str, Any] = {}
        for key in ("name", "category", "description", "icon"):
            if key in payload and payload[key] is not None:
                updates[key] = str(payload[key]).strip() if key != "description" else str(payload[key])
        if "name" in updates and not updates["name"]:
            raise AppError(CODE_BAD_REQUEST, "name 不能为空", field="name")
        if updates:
            self._apps.update_app(str(app_id), **updates)
        return self.get_app(str(app_id))

    # ------------------------------------------------------------- 供传输服务复用

    def register_managed_install(
        self,
        *,
        app_id: str,
        app_key: str = "",
        version: str,
        name: str,
        install_path: str,
        entry: str,
        args: list[str] | None = None,
        category: str = "",
        description: str = "",
        icon: str = "",
        source_id: str = "",
        source_url: str = "",
        digest: str = "",
        size_bytes: int = 0,
        risk: str = "unverified",
        manifest: list[dict] | None = None,
    ) -> dict:
        """下载完成后的安装登记（复用应用/安装/激活三张表）。"""
        now = time.time()
        app_row = self._apps.get_app(app_id)
        if app_row is None:
            app_row = {
                "id": app_id,
                "external_id": app_key,
                "source_id": source_id,
                "name": name or app_key or app_id,
                "category": category,
                "description": description,
                "icon": icon,
                "created_at": now,
                "updated_at": now,
            }
            self._apps.insert_app(app_row)
        else:
            updates: dict[str, Any] = {}
            if not app_row.get("external_id") and app_key:
                updates["external_id"] = app_key
            if not app_row.get("source_id") and source_id:
                updates["source_id"] = source_id
            if not app_row.get("name") and (name or app_key):
                updates["name"] = name or app_key
            if not app_row.get("category") and category:
                updates["category"] = category
            if not app_row.get("description") and description:
                updates["description"] = description
            if updates:
                self._apps.update_app(app_id, **updates)
                app_row = self._apps.get_app(app_id) or app_row

        existing = self._apps.find_install(
            app_id=app_id, version=version, source_id=source_id
        )
        install_id = (
            str(existing["id"]) if existing is not None else uuid.uuid4().hex[:16]
        )
        args_json = json.dumps(list(args or []), ensure_ascii=False)
        manifest_json = json.dumps(list(manifest or []), ensure_ascii=False)
        row = {
            "id": install_id,
            "app_id": app_id,
            "version": version,
            "name": name or app_key or app_id,
            "kind": "managed",
            "install_path": install_path,
            "entry": entry,
            "args_json": args_json,
            "category": category,
            "description": description,
            "icon": icon,
            "source_id": source_id,
            "source_url": source_url,
            "digest": digest,
            "size_bytes": int(size_bytes),
            "risk": risk,
            "manifest_json": manifest_json,
            "created_at": existing["created_at"] if existing else now,
            "updated_at": now,
        }
        if existing is None:
            self._apps.insert_install(row)
        else:
            self._apps.update_install(
                install_id,
                version=version,
                name=row["name"],
                kind="managed",
                install_path=install_path,
                entry=entry,
                args_json=args_json,
                category=category,
                description=description,
                icon=icon,
                source_id=source_id,
                source_url=source_url,
                digest=digest,
                size_bytes=int(size_bytes),
                risk=risk,
                manifest_json=manifest_json,
            )
        self._apps.set_active_install(app_id, install_id)
        has_bundle, bundle_services = self._bundle_info_for_install(row)
        return install_view(
            row,
            active=True,
            has_bundle=has_bundle,
            bundle_services=bundle_services,
        )

    def find_install(self, app_id: str, version: str, source_id: str | None = None) -> dict | None:
        return self._apps.find_install(
            app_id=app_id, version=version, source_id=source_id
        )

    def get_install(self, install_id: str, app_id: str = "") -> dict | None:
        """按安装 id 取原始安装记录（供插件部署能力/桥查询，不对外暴露列表视图）。"""
        row = self._apps.get_install(str(install_id))
        if row is None:
            return None
        if app_id and str(row.get("app_id") or "") != str(app_id):
            return None
        return row


__all__ = ["AppService"]
