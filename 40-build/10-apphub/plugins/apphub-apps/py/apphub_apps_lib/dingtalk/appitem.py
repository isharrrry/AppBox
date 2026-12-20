"""钉盘仓库的包识别与 AppItem（旧 AppBox 应用项）yml 读写。

规则（与需求约定一致）：
- 文件名 ``名称_版本.zip``：按**最后一个下划线**拆分，且版本段必须以数字开头；
例：``DemoApp_1.2.3.zip`` → ``DemoApp`` / ``1.2.3``，
``DemoLibTool_0101.zip`` → ``DemoLibTool`` / ``0101``；
- 与 zip 并列的同名 ``.yml/.yaml``（旧 AppBox ``AppItem`` 格式）优先级高于文件名拆分：
  优先匹配 ``<zip 去后缀>.yml``，再回退匹配 ``<名称>.yml``；
- 下载后的默认入口为 ``<名称>.exe``（AppItem 有 ``InitFile`` 时优先用 ``InitFile``），
  找不到再回退到现有入口探测；包根 ``apphub.yaml/apphub.yml`` 仍由部署模块按原逻辑解析。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from apphub.plugin_sdk import dump_yaml, load_yaml

_YML_SUFFIXES = (".yml", ".yaml")
_DIGEST_RE = re.compile(r"^[a-fA-F0-9]{64}$")


def _ci_get(mapping: Any, *names: str, default: Any = "") -> Any:
    if not isinstance(mapping, dict):
        return default
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y", "on")
    return False


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_rel_path(value: Any) -> str:
    """把包内相对路径规范化；绝对路径、盘符、``..`` 一律拒绝（返回空串）。"""
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        return ""
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return ""
    return "/".join(parts)


def human_size(size_bytes: int) -> str:
    value = float(max(0, int(size_bytes or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def parse_package_filename(filename: str) -> tuple[str, str] | None:
    """按“最后一个下划线且后半段以数字开头”拆分 ``名称_版本.zip``。

    返回 ``(名称, 版本)``；不匹配时返回 None。
    """
    name = Path(str(filename or "").replace("\\", "/")).name
    if not name.lower().endswith(".zip"):
        return None
    stem = name[:-4]
    if "_" not in stem:
        return None
    prefix, version = stem.rsplit("_", 1)
    prefix = prefix.strip()
    version = version.strip()
    if not prefix or not version or not version[0].isdigit():
        return None
    return prefix, version


def _unwrap_appitem(raw: Any) -> dict[str, Any]:
    """兼容单条 AppItem、AppList 列表与 {AppItem: {...}} 三种顶层写法。"""
    if isinstance(raw, list):
        if raw and isinstance(raw[0], dict):
            return raw[0]
        raise ValueError("AppItem 列表为空")
    if not isinstance(raw, dict):
        raise ValueError("AppItem yml 顶层必须是映射或列表")
    for key in ("AppList", "applist", "apps", "items"):
        value = raw.get(key)
        if isinstance(value, list):
            if value and isinstance(value[0], dict):
                return value[0]
            raise ValueError("AppItem 列表为空")
    for key in ("AppItem", "appitem"):
        value = raw.get(key)
        if isinstance(value, dict):
            return value
    return raw


def parse_appitem_raw(text: str) -> dict[str, Any]:
    """解析 AppItem yml 原文，返回原始映射（用于更新时保留未知字段）。"""
    raw = load_yaml(str(text or ""))
    return dict(_unwrap_appitem(raw))


def ensure_single_appitem_document(text: str) -> None:
    """更新同名 yml 前确认它只描述一条 AppItem，避免覆盖时丢掉多条目里的其它项。"""
    raw = load_yaml(str(text or ""))
    if isinstance(raw, list):
        raise ValueError("同名 yml 使用列表格式，拒绝覆盖更新")
    if isinstance(raw, dict):
        for key in ("AppList", "applist", "apps", "items", "AppItem", "appitem"):
            if key in raw:
                raise ValueError("同名 yml 使用包裹/列表格式，拒绝覆盖更新以免丢失外层字段")


def parse_appitem_text(
    text: str,
    *,
    default_name: str = "",
    default_version: str = "",
) -> dict[str, Any]:
    """把 AppItem yml 文本规范成目录条目字段；非法时抛 ValueError。"""
    raw = parse_appitem_raw(text)
    name = str(_ci_get(raw, "Name", "name", default="") or "").strip()
    uri = str(_ci_get(raw, "Uri", "UriKey", "app_key", "id", default="") or "").strip()
    version = str(_ci_get(raw, "Version", "version", default="") or "").strip()
    init_file = safe_rel_path(_ci_get(raw, "InitFile", "init_file", default=""))
    description = str(_ci_get(raw, "Description", "description", default="") or "").strip()
    category = str(_ci_get(raw, "Category", "category", default="") or "").strip()
    size_text = str(_ci_get(raw, "Size", "size_text", default="") or "").strip()
    icon = str(_ci_get(raw, "IconDept", "IconFile", "icon", default="") or "").strip()
    digest = str(_ci_get(raw, "Digest", "Sha256", "sha256", default="") or "").strip()
    if digest and not _DIGEST_RE.match(digest):
        digest = ""
    item_type_code = _as_int(_ci_get(raw, "AppItemTypeCode", "item_type", default=3), 3)
    plugin_hint = _as_bool(_ci_get(raw, "AppHubPlugin", "plugin_hint", default=False))

    fallback_name = str(default_name or "").strip()
    fallback_version = str(default_version or "").strip()
    app_key = uri or name or fallback_name
    if not app_key:
        raise ValueError("AppItem 缺少 Name/Uri，且文件名也无法提供应用标识")
    display_name = name or app_key
    final_version = version or fallback_version or "0.1"
    return {
        "app_key": app_key,
        "name": display_name,
        "version": final_version,
        "init_file": init_file,
        "description": description,
        "category": category,
        "size_text": size_text,
        "icon": icon,
        "digest": digest.lower() if digest else "",
        "item_type_code": item_type_code,
        "plugin_hint": plugin_hint,
        "raw": raw,
    }


def build_appitem_yaml(
    *,
    name: str,
    uri: str,
    version: str,
    init_file: str = "",
    description: str = "",
    category: str = "",
    size_text: str = "",
    app_hub_plugin: bool = False,
    existing: dict[str, Any] | None = None,
) -> str:
    """生成或更新同名 AppItem yml（保留 existing 里 apphub 不认识的字段）。"""
    data: dict[str, Any] = dict(existing or {})
    data["Name"] = str(name or uri).strip()
    data["Uri"] = str(uri or name).strip()
    data["Version"] = str(version or "0.1").strip()
    clean_init = safe_rel_path(init_file)
    if clean_init:
        data["InitFile"] = clean_init
    elif "InitFile" not in data:
        data["InitFile"] = ""
    if str(description or "").strip():
        data["Description"] = str(description).strip()
    elif "Description" not in data:
        data["Description"] = ""
    if str(category or "").strip():
        data["Category"] = str(category).strip()
    elif "Category" not in data:
        data["Category"] = ""
    if str(size_text or "").strip():
        data["Size"] = str(size_text).strip()
    data["AppItemTypeCode"] = 3  # 旧 AppBox 枚举：3 = 应用包（zip）
    if app_hub_plugin:
        data["AppHubPlugin"] = True
    return dump_yaml(data)


def _find_sidecar_yml(
    zip_name: str,
    files_by_lower: dict[str, dict[str, Any]],
    *,
    stripped_name: str = "",
) -> tuple[dict[str, Any], bool] | None:
    """在同一个钉盘目录里找与 zip 同名的 yml/yaml。"""
    stem = zip_name[:-4] if zip_name.lower().endswith(".zip") else zip_name
    candidates: list[tuple[str, bool]] = []
    for suffix in _YML_SUFFIXES:
        candidates.append((f"{stem}{suffix}", True))
    # 兼容旧习惯：<名称>.yml 与应用包同名（如 DemoApp_1.2.3.zip + DemoApp.yml）。
    if stripped_name and stripped_name != stem:
        for suffix in _YML_SUFFIXES:
            candidates.append((f"{stripped_name}{suffix}", False))
    for candidate, exact in candidates:
        found = files_by_lower.get(candidate.lower())
        if found is not None:
            return found, exact
    return None


def collect_drive_items(
    files: list[dict[str, Any]],
    *,
    read_yml: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """把递归扫描到的钉盘文件整理成仓库目录条目。

    ``files`` 中每项需含 ``node_id/name/folder_id/folder_path/size``；
    ``read_yml(node_id)`` 由调用方按需下载并列的 AppItem yml 文本（只在命中同名 yml 时调用）。
    """
    by_folder: dict[str, dict[str, dict[str, Any]]] = {}
    for entry in files:
        folder_key = str(entry.get("folder_id") or "")
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        by_folder.setdefault(folder_key, {})[name.lower()] = entry

    zip_entries = [
        entry
        for entry in files
        if str(entry.get("name") or "").lower().endswith(".zip")
    ]
    # 浅层优先、同层按路径与文件名稳定排序：重复 (app_key, version) 时保留更靠前的一份。
    zip_entries.sort(
        key=lambda item: (
            str(item.get("folder_path") or "").count("/"),
            str(item.get("folder_path") or "").lower(),
            str(item.get("name") or "").lower(),
        )
    )

    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen: set[tuple[str, str]] = set()
    for entry in zip_entries:
        zip_name = str(entry.get("name") or "")
        folder_key = str(entry.get("folder_id") or "")
        folder_path = str(entry.get("folder_path") or "")
        zip_node_id = str(entry.get("node_id") or "")
        zip_size = int(entry.get("size") or 0)
        parsed_name = parse_package_filename(zip_name)
        stripped_name = parsed_name[0] if parsed_name else ""
        sidecar_match = _find_sidecar_yml(
            zip_name,
            by_folder.get(folder_key, {}),
            stripped_name=stripped_name,
        )
        sidecar = sidecar_match[0] if sidecar_match else None
        sidecar_exact = bool(sidecar_match[1]) if sidecar_match else False

        appitem: dict[str, Any] | None = None
        source_kind = "filename"
        if sidecar is not None:
            yml_node_id = str(sidecar.get("node_id") or "")
            yml_name = str(sidecar.get("name") or "")
            if read_yml is not None and yml_node_id:
                try:
                    text = read_yml(yml_node_id)
                    appitem = parse_appitem_text(
                        text,
                        default_name=stripped_name or Path(zip_name).stem,
                        default_version=parsed_name[1] if parsed_name else "",
                    )
                    if (
                        not sidecar_exact
                        and parsed_name
                        and appitem["version"].lower() != parsed_name[1].lower()
                    ):
                        # 非精确同名（按 <名称>.yml 回退）但版本对不上，宁可回退文件名规则。
                        warnings.append(
                            f"{yml_name} 版本（{appitem['version']}）与 {zip_name} 不一致，未采用"
                        )
                        appitem = None
                    else:
                        source_kind = "appitem"
                except Exception as exc:  # noqa: BLE001 - 坏 yml 不拖垮整次刷新
                    warnings.append(f"{folder_path + '/' if folder_path else ''}{yml_name} 解析失败：{exc}")
            else:
                warnings.append(f"{zip_name} 旁边的 {yml_name or 'AppItem yml'} 无法读取，已按文件名规则识别")

        if appitem is None:
            if not parsed_name:
                continue
            name, version = parsed_name
            app_key = name
            display_name = name
            init_file = ""
            description = ""
            category = ""
            size_text = ""
            icon = ""
            digest = ""
            plugin_hint = False
            item_type_code = 3
            raw = {}
        else:
            app_key = str(appitem["app_key"])
            display_name = str(appitem["name"])
            version = str(appitem["version"])
            init_file = str(appitem["init_file"])
            description = str(appitem["description"])
            category = str(appitem["category"])
            size_text = str(appitem["size_text"])
            icon = str(appitem["icon"])
            digest = str(appitem["digest"])
            plugin_hint = bool(appitem["plugin_hint"])
            item_type_code = int(appitem["item_type_code"])
            raw = appitem.get("raw") or {}

        # 默认规则：下载解压后优先找 <名称>.exe；显式 InitFile 优先；
        # 有 AppItem 时“名称”取 Uri/app_key（包标识），避免显示名与真实 exe 不同而错失入口。
        entry_stem = app_key or display_name
        base_name = entry_stem.replace("\\", "/").split("/")[-1]
        default_entry = (
            base_name if base_name.lower().endswith(".exe") else f"{base_name}.exe"
        )
        entry_hint = init_file or safe_rel_path(default_entry) or ""
        dedupe_key = (app_key.lower(), version.lower())
        rel_path = str(
            entry.get("rel_path")
            or (f"{folder_path}/{zip_name}" if folder_path else zip_name)
        )
        if dedupe_key in seen:
            warnings.append(f"重复应用版本已跳过：{app_key} {version}（{rel_path}）")
            continue
        seen.add(dedupe_key)
        items.append(
            {
                "app_key": app_key,
                "version": version,
                "name": display_name,
                "category": category,
                "description": description or f"钉盘应用包：{rel_path}",
                "init_file": entry_hint,
                "item_type": 3,
                "size_text": size_text or human_size(zip_size),
                "icon": icon,
                "digest": digest,
                "extra": {
                    "download_node_id": zip_node_id,
                    "zip_name": zip_name,
                    "zip_size_bytes": zip_size,
                    "rel_path": rel_path,
                    # 只有 yml 真正被采用时才带回描述文件信息；读取/解析失败或版本不一致
                    # 已回退文件名规则时，不能在前端误标成“AppItem yml 生效”。
                    "yml_name": str(sidecar.get("name") or "") if sidecar and source_kind == "appitem" else "",
                    "yml_node_id": str(sidecar.get("node_id") or "") if sidecar and source_kind == "appitem" else "",
                    "entry_hint": entry_hint,
                    "source_kind": source_kind,
                    "appitem_type_code": item_type_code,
                    "appitem": raw if raw else {},
                    "plugin_hint": plugin_hint,
                    "unverified": not bool(digest),
                },
            }
        )

    return {"items": items, "warnings": warnings}


__all__ = [
    "parse_package_filename",
    "ensure_single_appitem_document",
    "parse_appitem_raw",
    "parse_appitem_text",
    "build_appitem_yaml",
    "collect_drive_items",
    "safe_rel_path",
    "human_size",
]
