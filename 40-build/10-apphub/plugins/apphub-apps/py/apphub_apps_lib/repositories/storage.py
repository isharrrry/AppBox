"""资源源、目录缓存与源元信息的持久化访问对象（只调用 SqliteStore 的接口）。"""

from __future__ import annotations

import json
import time
from typing import Any

class RepositoryStore:
    def __init__(self, store) -> None:
        self._store = store

    # ------------------------------------------------------------- 源

    def list_sources(self) -> list[dict]:
        return self._store.query("SELECT * FROM sources ORDER BY created_at ASC, id ASC")

    def get_source(self, source_id: str) -> dict | None:
        return self._store.query_one("SELECT * FROM sources WHERE id = ?", (source_id,))

    def upsert_source(self, row: dict, *, preserve_timestamps: bool = True) -> None:
        """写入一个源；已有同 id 时保留 created_at 以及上次成功/错误状态。"""
        existing = self.get_source(str(row["id"])) if preserve_timestamps else None
        now = time.time()
        created_at = float(existing["created_at"]) if existing else float(row.get("created_at") or now)
        last_ok_at = existing.get("last_ok_at") if existing else row.get("last_ok_at")
        last_error = str(existing.get("last_error") or "") if existing else str(row.get("last_error") or "")
        self._store.execute(
            "INSERT INTO sources (id, name, url, protocol, is_public, read_token_ref, write_token_ref, "
            "has_write, auth_id, space_id, space_type, space_name, root_folder_id, folder_id, folder_path, scan_depth, "
            "enabled, last_ok_at, last_error, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, url=excluded.url, protocol=excluded.protocol, "
            "is_public=excluded.is_public, read_token_ref=excluded.read_token_ref, "
            "write_token_ref=excluded.write_token_ref, has_write=excluded.has_write, enabled=excluded.enabled, "
            "auth_id=excluded.auth_id, space_id=excluded.space_id, space_type=excluded.space_type, space_name=excluded.space_name, "
            "root_folder_id=excluded.root_folder_id, folder_id=excluded.folder_id, "
            "folder_path=excluded.folder_path, scan_depth=excluded.scan_depth, "
            "updated_at=excluded.updated_at",
            (
                str(row["id"]),
                str(row.get("name") or ""),
                str(row.get("url") or ""),
                str(row.get("protocol") or "appbox"),
                1 if row.get("is_public") else 0,
                str(row.get("read_token_ref") or ""),
                str(row.get("write_token_ref") or ""),
                1 if row.get("has_write") else 0,
                str(row.get("auth_id") or ""),
                str(row.get("space_id") or ""),
                str(row.get("space_type") or ""),
                str(row.get("space_name") or ""),
                str(row.get("root_folder_id") or ""),
                str(row.get("folder_id") or ""),
                str(row.get("folder_path") or ""),
                max(1, int(row.get("scan_depth") or 3)),
                1 if row.get("enabled", True) else 0,
                last_ok_at,
                last_error,
                created_at,
                now,
            ),
        )

    def replace_sources(self, rows: list[dict]) -> list[str]:
        """整体替换源配置，返回被移除的 source_id 列表。"""
        existing_ids = {str(row["id"]) for row in self.list_sources()}
        incoming_ids = {str(row["id"]) for row in rows}
        removed = sorted(existing_ids - incoming_ids)
        with self._store.transaction() as conn:
            # 删除或换址后不能把旧目录、条件 GET 和手动直链带到另一仓库。
            previous = {str(row["id"]): row for row in self.list_sources()}
            changed = [row["id"] for row in rows if row["id"] in previous and any(
                row.get(key) != previous[row["id"]].get(key)
                for key in (
                    "url", "protocol", "auth_id", "space_id", "space_type", "root_folder_id",
                    "folder_id", "folder_path", "scan_depth",
                )
            )]
            for source_id in removed + changed:
                conn.execute("DELETE FROM source_catalog WHERE source_id = ?", (source_id,))
                conn.execute("DELETE FROM source_meta WHERE source_id = ?", (source_id,))
                conn.execute("UPDATE sources SET last_ok_at = NULL, last_error = '' WHERE id = ?", (source_id,))
            for source_id in removed:
                conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            for row in rows:
                existing = self._store.query_one(
                    "SELECT created_at, last_ok_at, last_error FROM sources WHERE id = ?",
                    (str(row["id"]),),
                )
                now = time.time()
                conn.execute(
                    "INSERT INTO sources (id, name, url, protocol, is_public, read_token_ref, write_token_ref, "
                    "has_write, auth_id, space_id, space_type, space_name, root_folder_id, folder_id, folder_path, scan_depth, "
                    "enabled, last_ok_at, last_error, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name, url=excluded.url, protocol=excluded.protocol, "
                    "is_public=excluded.is_public, read_token_ref=excluded.read_token_ref, "
                    "write_token_ref=excluded.write_token_ref, has_write=excluded.has_write, enabled=excluded.enabled, "
                    "auth_id=excluded.auth_id, space_id=excluded.space_id, space_type=excluded.space_type, space_name=excluded.space_name, "
                    "root_folder_id=excluded.root_folder_id, folder_id=excluded.folder_id, "
                    "folder_path=excluded.folder_path, scan_depth=excluded.scan_depth, "
                    "updated_at=excluded.updated_at",
                    (
                        str(row["id"]),
                        str(row.get("name") or ""),
                        str(row.get("url") or ""),
                        str(row.get("protocol") or "appbox"),
                        1 if row.get("is_public") else 0,
                        str(row.get("read_token_ref") or ""),
                        str(row.get("write_token_ref") or ""),
                        1 if row.get("has_write") else 0,
                        str(row.get("auth_id") or ""),
                        str(row.get("space_id") or ""),
                        str(row.get("space_type") or ""),
                        str(row.get("space_name") or ""),
                        str(row.get("root_folder_id") or ""),
                        str(row.get("folder_id") or ""),
                        str(row.get("folder_path") or ""),
                        max(1, int(row.get("scan_depth") or 3)),
                        1 if row.get("enabled", True) else 0,
                        existing.get("last_ok_at") if existing else row.get("last_ok_at"),
                        str(existing.get("last_error") or "") if existing else str(row.get("last_error") or ""),
                        float(existing["created_at"]) if existing else float(row.get("created_at") or now),
                        now,
                    ),
                )
        return removed

    def insert_sources(self, rows: list[dict]) -> None:
        """原子追加新源（不改动已有行）；调用方需先完成全部校验并保证 id 不重复。"""
        if not rows:
            return
        now = time.time()
        with self._store.transaction() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO sources (id, name, url, protocol, is_public, read_token_ref, write_token_ref, "
                    "has_write, auth_id, space_id, space_type, space_name, root_folder_id, folder_id, folder_path, scan_depth, "
                    "enabled, last_ok_at, last_error, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(row["id"]),
                        str(row.get("name") or ""),
                        str(row.get("url") or ""),
                        str(row.get("protocol") or "appbox"),
                        1 if row.get("is_public") else 0,
                        str(row.get("read_token_ref") or ""),
                        str(row.get("write_token_ref") or ""),
                        1 if row.get("has_write") else 0,
                        str(row.get("auth_id") or ""),
                        str(row.get("space_id") or ""),
                        str(row.get("space_type") or ""),
                        str(row.get("space_name") or ""),
                        str(row.get("root_folder_id") or ""),
                        str(row.get("folder_id") or ""),
                        str(row.get("folder_path") or ""),
                        max(1, int(row.get("scan_depth") or 3)),
                        1 if row.get("enabled", True) else 0,
                        row.get("last_ok_at"),
                        str(row.get("last_error") or ""),
                        float(row.get("created_at") or now),
                        float(row.get("updated_at") or now),
                    ),
                )

    def mark_source_ok(self, source_id: str, when: float | None = None) -> None:
        now = time.time() if when is None else when
        self._store.execute(
            "UPDATE sources SET last_ok_at = ?, last_error = '', updated_at = ? WHERE id = ?",
            (now, now, source_id),
        )

    def mark_source_error(self, source_id: str, error: str) -> None:
        self._store.execute(
            "UPDATE sources SET last_error = ?, updated_at = ? WHERE id = ?",
            (str(error or ""), time.time(), source_id),
        )

    # ------------------------------------------------------------- 目录缓存

    def replace_catalog(self, source_id: str, items: list[dict]) -> None:
        """替换远端目录，同时保留用户手动登记的直链条目。"""
        # 在同一写事务内替换远端行，避免刷新与用户增删互相覆盖。远端同键优先。
        now = time.time()
        with self._store.transaction() as conn:
            conn.execute(
                "DELETE FROM source_catalog WHERE source_id = ? AND "
                "coalesce(json_extract(extra_json, '$.manual'), 0) != 1", (source_id,)
            )
            for item in items:
                extra = item.get("extra")
                extra_json = (
                    extra
                    if isinstance(extra, str)
                    else json.dumps(extra or {}, ensure_ascii=False)
                )
                conn.execute(
                    "INSERT OR REPLACE INTO source_catalog (source_id, app_key, version, name, category, description, "
                    "init_file, item_type, size_text, icon, digest, extra_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        str(item.get("app_key") or ""),
                        str(item.get("version") or ""),
                        str(item.get("name") or ""),
                        str(item.get("category") or ""),
                        str(item.get("description") or ""),
                        str(item.get("init_file") or ""),
                        int(item.get("item_type") or 0),
                        str(item.get("size_text") or ""),
                        str(item.get("icon") or ""),
                        str(item.get("digest") or ""),
                        extra_json,
                        now,
                    ),
                )

    def _catalog_filters(
        self,
        *,
        q: str = "",
        category: str = "",
        source_id: str = "",
        source_ids: list[str] | None = None,
        only_enabled: bool = True,
    ) -> tuple[str, list[Any]]:
        clauses = ["1 = 1"]
        params: list[Any] = []
        if only_enabled:
            clauses.append("s.enabled = 1")
        if source_ids is not None:
            placeholders = ",".join("?" for _ in source_ids) or "NULL"
            clauses.append(f"c.source_id IN ({placeholders})")
            params.extend(source_ids)
        if source_id:
            clauses.append("c.source_id = ?")
            params.append(source_id)
        if category:
            clauses.append("c.category = ?")
            params.append(category)
        q = str(q or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(c.name LIKE ? OR c.app_key LIKE ? OR c.description LIKE ? OR c.category LIKE ?)"
            )
            params.extend([like, like, like, like])
        return " AND ".join(clauses), params

    def list_categories(self, source_ids: list[str]) -> list[str]:
        where, params = self._catalog_filters(source_ids=source_ids)
        rows = self._store.query(
            "SELECT DISTINCT c.category FROM source_catalog c JOIN sources s ON s.id=c.source_id "
            f"WHERE {where} AND c.category != '' ORDER BY c.category COLLATE NOCASE", params,
        )
        return [row["category"] for row in rows]

    def list_catalog(
        self,
        *,
        q: str = "",
        category: str = "",
        source_id: str = "",
        page: int = 1,
        page_size: int = 100,
        grouped: bool = False,
        source_ids: list[str] | None = None,
        only_enabled: bool = True,
    ) -> list[dict]:
        where, params = self._catalog_filters(
            q=q, category=category, source_id=source_id, source_ids=source_ids, only_enabled=only_enabled
        )
        offset = max(0, (max(1, int(page)) - 1) * max(1, int(page_size)))
        if grouped:
            # 先筛选，再按应用分页。外层复用筛选条件，不能把同 key 的私有源带回来。
            rows = self._store.query(
                "WITH page_keys AS ("
                "SELECT c.app_key, MIN(c.name COLLATE NOCASE) AS label FROM source_catalog c "
                "JOIN sources s ON s.id = c.source_id "
                f"WHERE {where} GROUP BY c.app_key ORDER BY label COLLATE NOCASE, c.app_key LIMIT ? OFFSET ?) "
                "SELECT c.*, s.name AS source_name FROM page_keys p "
                "JOIN source_catalog c ON c.app_key = p.app_key JOIN sources s ON s.id = c.source_id "
                f"WHERE {where} ORDER BY p.label COLLATE NOCASE, p.app_key, c.version DESC, c.source_id",
                [*params, int(page_size), offset, *params],
            )
        else:
            rows = self._store.query(
                "SELECT c.*, s.name AS source_name FROM source_catalog c "
                "JOIN sources s ON s.id = c.source_id "
                f"WHERE {where} ORDER BY s.created_at ASC, c.name COLLATE NOCASE ASC, c.version DESC "
                "LIMIT ? OFFSET ?",
                [*params, int(page_size), offset],
            )
        for row in rows:
            try:
                row["extra"] = json.loads(row.get("extra_json") or "{}")
            except ValueError:
                row["extra"] = {}
            if not isinstance(row.get("extra"), dict):
                row["extra"] = {}
        return rows

    def count_catalog(
        self,
        *,
        grouped: bool = False,
        q: str = "",
        category: str = "",
        source_id: str = "",
        source_ids: list[str] | None = None,
        only_enabled: bool = True,
    ) -> int:
        where, params = self._catalog_filters(
            q=q, category=category, source_id=source_id, source_ids=source_ids, only_enabled=only_enabled
        )
        count = "COUNT(DISTINCT c.app_key)" if grouped else "COUNT(*)"
        row = self._store.query_one(
            f"SELECT {count} AS n FROM source_catalog c "
            "JOIN sources s ON s.id = c.source_id "
            f"WHERE {where}",
            params,
        )
        return int(row["n"]) if row else 0

    def count_source_rows(self, source_id: str) -> int:
        """统计某个源在目录缓存里的行数（原 usecase 内联 SQL 下沉到存储层）。"""
        row = self._store.query_one(
            "SELECT COUNT(*) AS n FROM source_catalog WHERE source_id = ?",
            (str(source_id),),
        )
        return int(row["n"]) if row else 0

    def get_catalog_item(self, source_id: str, app_key: str, version: str) -> dict | None:
        row = self._store.query_one(
            "SELECT c.*, s.name AS source_name FROM source_catalog c "
            "JOIN sources s ON s.id = c.source_id "
            "WHERE c.source_id = ? AND c.app_key = ? AND c.version = ? LIMIT 1",
            (source_id, app_key, version),
        )
        if row is None:
            return None
        try:
            row["extra"] = json.loads(row.get("extra_json") or "{}")
        except ValueError:
            row["extra"] = {}
        if not isinstance(row.get("extra"), dict):
            row["extra"] = {}
        return row

    def upsert_catalog_item(self, source_id: str, item: dict) -> bool:
        """新增或更新单条目录记录，不影响远端同步的其他目录项。"""
        return bool(self._store.execute(
            "INSERT INTO source_catalog (source_id, app_key, version, name, category, description, "
            "init_file, item_type, size_text, icon, digest, extra_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id, app_key, version) DO UPDATE SET name=excluded.name, "
            "category=excluded.category, description=excluded.description, init_file=excluded.init_file, "
            "item_type=excluded.item_type, size_text=excluded.size_text, digest=excluded.digest, "
            "extra_json=excluded.extra_json, updated_at=excluded.updated_at "
            "WHERE json_extract(source_catalog.extra_json, '$.manual') = 1",
            (
                source_id, str(item.get("app_key") or ""), str(item.get("version") or ""),
                str(item.get("name") or ""), str(item.get("category") or ""),
                str(item.get("description") or ""), str(item.get("init_file") or ""),
                int(item.get("item_type") or 0), str(item.get("size_text") or ""),
                str(item.get("icon") or ""), str(item.get("digest") or ""),
                json.dumps(item.get("extra") or {}, ensure_ascii=False), time.time(),
            ),
        ))

    def delete_manual_item(self, source_id: str, app_key: str, version: str) -> bool:
        return bool(self._store.execute(
            "DELETE FROM source_catalog WHERE source_id=? AND app_key=? AND version=? "
            "AND json_extract(extra_json, '$.manual') = 1", (source_id, app_key, version),
        ))

    def count_source_catalog(self, source_id: str) -> int:
        row = self._store.query_one(
            "SELECT COUNT(*) AS n FROM source_catalog WHERE source_id = ?", (source_id,)
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------- 元信息

    def get_meta(self, source_id: str) -> dict | None:
        return self._store.query_one(
            "SELECT * FROM source_meta WHERE source_id = ?", (source_id,)
        )

    def upsert_meta(
        self,
        source_id: str,
        *,
        fetched_at: float | None = None,
        etag: str = "",
        last_modified: str = "",
        content_sha: str = "",
        entry_count: int = 0,
        error: str = "",
    ) -> None:
        self._store.execute(
            "INSERT INTO source_meta (source_id, fetched_at, etag, last_modified, content_sha, entry_count, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET fetched_at=excluded.fetched_at, etag=excluded.etag, "
            "last_modified=excluded.last_modified, content_sha=excluded.content_sha, "
            "entry_count=excluded.entry_count, error=excluded.error",
            (
                source_id,
                time.time() if fetched_at is None else fetched_at,
                str(etag or ""),
                str(last_modified or ""),
                str(content_sha or ""),
                int(entry_count or 0),
                str(error or ""),
            ),
        )

    def mark_meta_error(self, source_id: str, error: str) -> None:
        """刷新失败只更新 error，保留上次有效目录与校验信息。"""
        existing = self.get_meta(source_id)
        if existing is None:
            self.upsert_meta(source_id, entry_count=0, error=error)
            return
        self._store.execute(
            "UPDATE source_meta SET error = ? WHERE source_id = ?",
            (str(error or ""), source_id),
        )

    # ------------------------------------------------------------- 展示/关联

    def get_resource_server_settings(self) -> dict:
        row = self._store.query_one(
            "SELECT enabled, bind_host, bind_port, allow_upload FROM resource_server_settings WHERE id = 1"
        )
        if row is None:
            return {
                "enabled": False,
                "bind_host": "0.0.0.0",
                "bind_port": 7500,
                "allow_upload": False,
            }
        return {
            "enabled": bool(row.get("enabled")),
            "bind_host": str(row.get("bind_host") or "0.0.0.0"),
            "bind_port": int(row.get("bind_port") or 7500),
            "allow_upload": bool(row.get("allow_upload")),
        }

    def find_installed(self, source_id: str, app_id: str, version: str) -> str:
        row = self._store.query_one(
            "SELECT id FROM installs WHERE source_id = ? AND app_id = ? AND version = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (source_id, app_id, version),
        )
        return str(row["id"]) if row else ""

    def find_transfer(self, source_id: str, app_key: str, version: str) -> str:
        row = self._store.query_one(
            "SELECT id FROM transfers WHERE source_id = ? AND app_key = ? AND version = ? "
            "AND state NOT IN ('canceled', 'failed') ORDER BY created_at DESC LIMIT 1",
            (source_id, app_key, version),
        )
        return str(row["id"]) if row else ""

    def pause_transfers_for_invalid_sources(self, active_source_ids: list[str]) -> None:
        """源被移除/禁用时，把属于失效源的活动任务置为 paused。

        下载线程会在下一次进度检查时看到数据库里的 paused 状态并保存断点，
        不会继续覆盖状态；已安装版本不受影响。
        """
        active = [str(item) for item in active_source_ids]
        if not active:
            self._store.execute(
                "UPDATE transfers SET state = 'paused', speed_bps = 0, updated_at = ? "
                "WHERE state IN ('queued', 'downloading')",
                (time.time(),),
            )
            return
        placeholders = ",".join("?" for _ in active)
        self._store.execute(
            f"UPDATE transfers SET state = 'paused', speed_bps = 0, updated_at = ? "
            f"WHERE state IN ('queued', 'downloading') AND source_id NOT IN ({placeholders})",
            [time.time(), *active],
        )


__all__ = ["RepositoryStore"]
