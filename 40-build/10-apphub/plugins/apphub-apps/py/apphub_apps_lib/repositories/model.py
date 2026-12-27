"""仓库模块的数据视图与字段名（对齐 API 契约 §2）。"""

from __future__ import annotations

import base64
import binascii
import re


def catalog_icon(value: str) -> tuple[bytes, str] | None:
    """只接受清单内的位图。旧 AppBox 可能把 PNG 标记成 JPEG，按文件头确定类型。"""
    if len(value) > 256 * 1024:
        return None
    header, _, payload = value.partition(",")
    if not re.fullmatch(r"data:image/(?:png|jpe?g|gif|webp|x-icon|vnd.microsoft.icon|bmp);base64", header, re.I):
        return None
    try:
        data = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    for magic, media in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                         (b"GIF8", "image/gif"), (b"\x00\x00\x01\x00", "image/x-icon"), (b"BM", "image/bmp")):
        if data.startswith(magic):
            return data, media
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return data, "image/webp"
    return None


def mask_token(token: str) -> str:
    """只回显尾 4 位，长度不足时全遮（与 credentials.mask_token 同口径）。"""
    text = str(token or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return "****" + text[-4:]


def source_public_view(
    row: dict,
    *,
    token: str = "",
    write_token: str = "",
    stale: bool = False,
    entry_count: int = 0,
) -> dict:
    """设置页/仓库页共用的源视图；只暴露令牌掩码，不返回明文。"""
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "url": str(row.get("url") or ""),
        "protocol": str(row.get("protocol") or "appbox"),
        "enabled": bool(row.get("enabled")),
        "is_public": bool(row.get("is_public")),
        "has_token": bool(token),
        "token_mask": mask_token(token),
        "read_token_mask": mask_token(token),
        "has_write_token": bool(write_token),
        "write_token_mask": mask_token(write_token),
        "auth_id": str(row.get("auth_id") or ""),
        "space_id": str(row.get("space_id") or ""),
        "space_type": str(row.get("space_type") or ""),
        "space_name": str(row.get("space_name") or ""),
        "root_folder_id": str(row.get("root_folder_id") or ""),
        "folder_id": str(row.get("folder_id") or ""),
        "folder_path": str(row.get("folder_path") or ""),
        "scan_depth": int(row.get("scan_depth") or 3),
        "last_ok_at": row.get("last_ok_at"),
        "last_error": str(row.get("last_error") or ""),
        "stale": bool(stale),
        "entry_count": int(entry_count or 0),
    }


def source_summary_view(row: dict, meta: dict | None) -> dict:
    """`GET /api/repositories` 里的源摘要（契约字段子集）。"""
    meta = meta or {}
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "protocol": str(row.get("protocol") or "appbox"),
        "enabled": bool(row.get("enabled")),
        "is_public": bool(row.get("is_public")),
        "last_ok_at": row.get("last_ok_at"),
        "last_error": str(row.get("last_error") or ""),
        "stale": bool(meta.get("error")),
        "entry_count": int(meta.get("entry_count") or 0),
        "auth_id": str(row.get("auth_id") or ""),
        "space_id": str(row.get("space_id") or ""),
        "space_type": str(row.get("space_type") or ""),
        "space_name": str(row.get("space_name") or ""),
        "folder_id": str(row.get("folder_id") or ""),
        "folder_path": str(row.get("folder_path") or ""),
        "scan_depth": int(row.get("scan_depth") or 3),
    }


def _clean_posix_path(value: object) -> str:
    """把路径规整成 `/` 分隔的相对路径；空段与 `.` 忽略。"""
    text = str(value or "").replace("\\", "/").strip()
    return "/".join(part for part in text.split("/") if part not in ("", "."))


def _join_posix(*parts: object) -> str:
    cleaned = [_clean_posix_path(part) for part in parts]
    return "/".join(part for part in cleaned if part)


def catalog_item_view(
    row: dict,
    *,
    installed: bool,
    install_id: str,
    transfer_id: str,
    source: dict | None = None,
) -> dict:
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    icon = str(row.get("icon") or "")
    source_row = source if isinstance(source, dict) else {}
    protocol = str(source_row.get("protocol") or row.get("protocol") or "appbox")
    space_name = folder_path = zip_name = full_path = yml_name = source_kind = ""
    if protocol == "dingtalk":
        # 钉盘条目的完整路径 = 空间名 + 仓库源起始目录 + 扫描到的子目录 + zip 文件名。
        # 兼容旧目录缓存：extra 里没有新字段时，从 rel_path 反推目录与文件名。
        rel_path = _clean_posix_path(extra.get("rel_path") or "")
        space_name = str(
            extra.get("space_name")
            or source_row.get("space_name")
            or source_row.get("name")
            or ""
        ).strip()
        source_folder = _clean_posix_path(source_row.get("folder_path") or "")
        rel_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        folder_path = _join_posix(source_folder, rel_dir)
        zip_name = str(extra.get("zip_name") or "").strip() or (
            rel_path.rsplit("/", 1)[-1] if rel_path else ""
        )
        full_path = _join_posix(space_name, folder_path, zip_name)
        yml_name = str(extra.get("yml_name") or "").strip()
        source_kind = str(extra.get("source_kind") or "").strip()
    return {
        "has_icon": len(icon) <= 256 * 1024 and icon.lower().startswith("data:image/"),
        "published_at": extra.get("published_at"),
        "updated_at": extra.get("updated_at"),
        "catalog_updated_at": row.get("updated_at"),
        "source_id": str(row.get("source_id") or ""),
        "source_name": str(row.get("source_name") or ""),
        "app_key": str(row.get("app_key") or ""),
        "version": str(row.get("version") or ""),
        "name": str(row.get("name") or ""),
        "category": str(row.get("category") or ""),
        "description": str(row.get("description") or ""),
        "init_file": str(row.get("init_file") or ""),
        "item_type": int(row.get("item_type") or 0),
        "size_text": str(row.get("size_text") or ""),
        "digest": str(row.get("digest") or ""),
        "installed": bool(installed),
        "install_id": str(install_id or ""),
        "transfer_id": str(transfer_id or ""),
        # 旧 AppBox 目录的可选提示位：前端仓库卡片据此提前显示「含插件」徽标。
        "plugin_hint": bool(extra.get("plugin_hint")),
        "manual": bool((row.get("extra") or {}).get("manual")) if isinstance(row.get("extra"), dict) else False,
        "rel_path": str(extra.get("rel_path") or ""),
        # 钉盘源的定位信息（非钉盘源为空串）：让界面无需再拼来源名就能展示完整路径。
        "protocol": protocol,
        "space_name": space_name,
        "folder_path": folder_path,
        "zip_name": zip_name,
        "full_path": full_path,
        "yml_name": yml_name,
        "source_kind": source_kind,
    }


__all__ = ["source_public_view", "source_summary_view", "catalog_item_view"]
