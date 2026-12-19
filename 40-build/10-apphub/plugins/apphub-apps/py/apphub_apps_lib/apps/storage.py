"""应用/安装记录/激活版本的持久化访问对象（只调用 SqliteStore 的接口）。

实现放在 application 层以满足依赖方向门禁；`adapters/outbound/sqlite_catalog/apps_store.py`
对外转出同名类。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from apphub_apps_lib.apps.model import MAX_CATALOG_ICON_BYTES

_APP_COLUMNS = (
    "id",
    "external_id",
    "source_id",
    "name",
    "category",
    "description",
    "icon",
    "last_used_at",
    "created_at",
    "updated_at",
)

_INSTALL_COLUMNS = (
    "id",
    "app_id",
    "version",
    "name",
    "kind",
    "install_path",
    "entry",
    "args_json",
    "category",
    "description",
    "icon",
    "source_id",
    "source_url",
    "digest",
    "size_bytes",
    "risk",
    "manifest_json",
    "created_at",
    "updated_at",
)


class AppsStore:
    def __init__(self, store) -> None:
        self._store = store

    # ------------------------------------------------------------- 应用

    def list_apps(self) -> list[dict]:
        return self._store.query(
            "SELECT * FROM apps ORDER BY created_at DESC, id ASC"
        )

    def get_app(self, app_id: str) -> dict | None:
        return self._store.query_one("SELECT * FROM apps WHERE id = ?", (app_id,))

    def insert_app(self, row: dict) -> None:
        now = float(row.get("created_at") or time.time())
        params = (
            row["id"],
            str(row.get("external_id") or ""),
            str(row.get("source_id") or ""),
            str(row.get("name") or ""),
            str(row.get("category") or ""),
            str(row.get("description") or ""),
            str(row.get("icon") or ""),
            float(row.get("last_used_at") or 0.0),
            now,
            float(row.get("updated_at") or now),
        )
        self._store.execute(
            "INSERT INTO apps (id, external_id, source_id, name, category, description, icon, last_used_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params,
        )

    def update_app(self, app_id: str, **fields: Any) -> None:
        allowed = {
            key: value
            for key, value in fields.items()
            if key in ("external_id", "source_id", "name", "category", "description", "icon", "last_used_at")
        }
        if not allowed:
            return
        allowed["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        params = [str(value) if key != "updated_at" else value for key, value in allowed.items()]
        params.append(app_id)
        self._store.execute(f"UPDATE apps SET {assignments} WHERE id = ?", params)

    def mark_app_used(self, app_id: str, at: float | None = None) -> None:
        """记录应用最近一次被打开（启动）的时间；不影响 updated_at 等元信息。"""
        self._store.execute(
            "UPDATE apps SET last_used_at = ? WHERE id = ?",
            (float(at if at is not None else time.time()), app_id),
        )

    # ------------------------------------------------------------- 安装

    def list_installs(self, app_id: str) -> list[dict]:
        """按应用列安装版本；install.icon 为空时用目录缓存里的内嵌位图兜底。

        - 只做一次 LEFT JOIN，不按版本追加查询，避免 N+1；
        - 只接受 `data:image/...` 且不超过 256 KiB 的目录图标，路径/URL 不兜底；
        - 原始 `icon` 列保持不变，额外列 `catalog_icon` 只给 install_view 用，
          open_app 等既有安装操作不受影响。
        """
        return self._store.query(
            "SELECT i.*, "
            "CASE WHEN TRIM(COALESCE(i.icon, '')) = '' "
            "AND COALESCE(i.source_id, '') <> '' "
            "AND COALESCE(a.external_id, '') <> '' "
            "AND c.icon LIKE 'data:image/%' "
            "AND LENGTH(CAST(c.icon AS BLOB)) <= ? "
            "THEN c.icon ELSE '' END AS catalog_icon "
            "FROM installs i "
            "LEFT JOIN apps a ON a.id = i.app_id "
            "LEFT JOIN source_catalog c ON c.source_id = i.source_id "
            "AND c.app_key = a.external_id AND c.version = i.version "
            "WHERE i.app_id = ? "
            "ORDER BY i.created_at DESC, i.id ASC",
            (MAX_CATALOG_ICON_BYTES, app_id),
        )

    def get_install(self, install_id: str) -> dict | None:
        return self._store.query_one(
            "SELECT * FROM installs WHERE id = ?", (install_id,)
        )

    def find_install(
        self,
        *,
        app_id: str,
        version: str,
        source_id: str | None = None,
        install_path: str | None = None,
    ) -> dict | None:
        """按应用+版本查找现有安装；用于导入幂等与下载复用。"""
        sql = "SELECT * FROM installs WHERE app_id = ? AND version = ?"
        params: list[Any] = [app_id, version]
        if source_id is not None:
            sql += " AND source_id = ?"
            params.append(source_id)
        if install_path is not None:
            sql += " AND install_path = ?"
            params.append(install_path)
        sql += " ORDER BY created_at DESC LIMIT 1"
        return self._store.query_one(sql, params)

    def list_installs_by_source(self, source_id: str) -> list[dict]:
        return self._store.query(
            "SELECT * FROM installs WHERE source_id = ? ORDER BY created_at DESC",
            (source_id,),
        )

    def insert_install(self, row: dict) -> None:
        now = float(row.get("created_at") or time.time())
        params = (
            row["id"],
            row["app_id"],
            str(row.get("version") or ""),
            str(row.get("name") or ""),
            str(row.get("kind") or "reference"),
            str(row.get("install_path") or ""),
            str(row.get("entry") or ""),
            str(row.get("args_json") or "[]"),
            str(row.get("category") or ""),
            str(row.get("description") or ""),
            str(row.get("icon") or ""),
            str(row.get("source_id") or ""),
            str(row.get("source_url") or ""),
            str(row.get("digest") or ""),
            int(row.get("size_bytes") or 0),
            str(row.get("risk") or ""),
            str(row.get("manifest_json") or ""),
            now,
            float(row.get("updated_at") or now),
        )
        self._store.execute(
            "INSERT INTO installs (id, app_id, version, name, kind, install_path, entry, args_json, "
            "category, description, icon, source_id, source_url, digest, size_bytes, risk, manifest_json, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params,
        )

    def update_install(self, install_id: str, **fields: Any) -> None:
        allowed_keys = {
            "version",
            "name",
            "kind",
            "install_path",
            "entry",
            "args_json",
            "category",
            "description",
            "icon",
            "source_id",
            "source_url",
            "digest",
            "size_bytes",
            "risk",
            "manifest_json",
        }
        allowed = {key: value for key, value in fields.items() if key in allowed_keys}
        if not allowed:
            return
        allowed["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        params = list(allowed.values())
        params.append(install_id)
        self._store.execute(
            f"UPDATE installs SET {assignments} WHERE id = ?", params
        )

    # ------------------------------------------------------------- 激活版本

    def get_active_install_id(self, app_id: str) -> str:
        row = self._store.query_one(
            "SELECT install_id FROM active_installs WHERE app_id = ?", (app_id,)
        )
        return str(row["install_id"]) if row else ""

    def set_active_install(self, app_id: str, install_id: str) -> None:
        self._store.execute(
            "INSERT INTO active_installs (app_id, install_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(app_id) DO UPDATE SET install_id = excluded.install_id, updated_at = excluded.updated_at",
            (app_id, install_id, time.time()),
        )

    def path(self) -> Path:
        return self._store.path


__all__ = ["AppsStore"]
