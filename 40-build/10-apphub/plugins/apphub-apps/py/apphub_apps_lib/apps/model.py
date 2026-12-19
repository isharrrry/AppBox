"""应用与安装记录的数据视图（字段名严格对齐 API 契约 §1）。"""

from __future__ import annotations

import json
import re
from typing import Any

# 目录缓存图标兜底上限：只收内嵌位图 data:image/...;base64,...，且不超过 256 KiB。
MAX_CATALOG_ICON_BYTES = 256 * 1024
_DATA_IMAGE_ICON = re.compile(
    r"^data:image/(?:png|jpe?g|gif|webp|bmp|x-icon|vnd\.microsoft\.icon);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)


def safe_catalog_icon(value: Any) -> str:
    """目录缓存图标兜底：仅接受内嵌位图 data URI，拒绝任意文件路径/URL 与超限内容。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text.encode("utf-8")) > MAX_CATALOG_ICON_BYTES:
        return ""
    if _DATA_IMAGE_ICON.match(text) is None:
        return ""
    return text


def parse_args(args_json: str) -> list[str]:
    try:
        value = json.loads(args_json or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def install_view(
    row: dict,
    *,
    active: bool = False,
    has_bundle: bool = False,
    bundle_services: list[str] | tuple[str, ...] | None = None,
) -> dict:
    icon = str(row.get("icon") or "")
    if not icon.strip():
        # 只有安装记录自己没图标时才用目录缓存兜底；原 icon 永远优先。
        icon = safe_catalog_icon(row.get("catalog_icon"))
    created_at = float(row.get("created_at") or 0.0)
    updated_at = float(row.get("updated_at") or created_at)
    return {
        "id": str(row.get("id") or ""),
        "app_id": str(row.get("app_id") or ""),
        "version": str(row.get("version") or ""),
        "name": str(row.get("name") or ""),
        "kind": str(row.get("kind") or "reference"),
        "install_path": str(row.get("install_path") or ""),
        "entry": str(row.get("entry") or ""),
        "args": parse_args(row.get("args_json") or "[]"),
        "category": str(row.get("category") or ""),
        "description": str(row.get("description") or ""),
        "icon": icon,
        "source_id": str(row.get("source_id") or ""),
        "source_url": str(row.get("source_url") or ""),
        "digest": str(row.get("digest") or ""),
        "size_bytes": int(row.get("size_bytes") or 0),
        "risk": str(row.get("risk") or ""),
        "active": bool(active),
        "has_bundle": bool(has_bundle),
        "bundle_services": [str(item) for item in (bundle_services or [])],
        "created_at": created_at,
        "updated_at": updated_at,
    }


def app_view(
    app_row: dict,
    installs: list[dict],
    *,
    active_install_id: str,
    has_bundle: bool = False,
    bundle_services: list[str] | None = None,
    install_bundles: dict[str, tuple[bool, list[str]]] | None = None,
) -> dict:
    actual_active = active_install_id or (str(installs[0]["id"]) if installs else "")
    bundle_map = install_bundles or {}
    views: list[dict] = []
    for row in installs:
        install_id = str(row.get("id") or "")
        if install_id in bundle_map:
            row_has_bundle, row_services = bundle_map[install_id]
        elif install_bundles is None and install_id == actual_active:
            # 直接调用 app_view 的旧路径：至少让当前版本继承顶层摘要。
            row_has_bundle, row_services = bool(has_bundle), list(bundle_services or [])
        else:
            row_has_bundle, row_services = False, []
        views.append(
            install_view(
                row,
                active=install_id == actual_active,
                has_bundle=row_has_bundle,
                bundle_services=row_services,
            )
        )
    created_at = float(app_row.get("created_at") or 0.0)
    updated_at = float(app_row.get("updated_at") or created_at)
    install_times = [float(item.get("created_at") or 0.0) for item in installs]
    installed_at = max(install_times) if install_times else created_at
    return {
        "id": str(app_row.get("id") or ""),
        "external_id": str(app_row.get("external_id") or ""),
        "name": str(app_row.get("name") or ""),
        "category": str(app_row.get("category") or ""),
        "description": str(app_row.get("description") or ""),
        "icon": str(app_row.get("icon") or ""),
        "active_install_id": actual_active,
        "installs": views,
        "has_bundle": bool(has_bundle),
        "bundle_services": list(bundle_services or []),
        # 安装时间（最近一次安装版本的创建时间）与最近使用时间供列表排序/展示使用。
        "installed_at": float(installed_at or created_at),
        "last_used_at": float(app_row.get("last_used_at") or 0.0),
        "created_at": created_at,
        "updated_at": updated_at,
    }


__all__ = [
    "MAX_CATALOG_ICON_BYTES",
    "parse_args",
    "safe_catalog_icon",
    "install_view",
    "app_view",
]
