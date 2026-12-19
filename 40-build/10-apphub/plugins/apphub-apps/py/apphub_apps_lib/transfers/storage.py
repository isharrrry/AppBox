"""下载任务（transfers 表）的持久化访问对象（只调用 SqliteStore 的接口）。"""

from __future__ import annotations

import json
import time
from typing import Any

_UPDATABLE = {
    "name",
    "url",
    "kind",
    "state",
    "part_path",
    "target_path",
    "total_bytes",
    "received_bytes",
    "speed_bps",
    "error",
    "digest_expected",
    "digest_actual",
    "etag",
    "install_id",
    "cleanup_paths_json",
}


class TransferStore:
    def __init__(self, store) -> None:
        self._store = store

    def insert(self, row: dict) -> None:
        now = float(row.get("created_at") or time.time())
        cleanup = row.get("cleanup_paths")
        cleanup_json = (
            cleanup
            if isinstance(cleanup, str)
            else json.dumps(cleanup or [], ensure_ascii=False)
        )
        self._store.execute(
            "INSERT INTO transfers (id, source_id, app_key, version, name, url, kind, state, "
            "part_path, target_path, total_bytes, received_bytes, speed_bps, error, "
            "digest_expected, digest_actual, etag, install_id, cleanup_paths_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(row["id"]),
                str(row.get("source_id") or ""),
                str(row.get("app_key") or ""),
                str(row.get("version") or ""),
                str(row.get("name") or ""),
                str(row.get("url") or ""),
                str(row.get("kind") or "download"),
                str(row.get("state") or "queued"),
                str(row.get("part_path") or ""),
                str(row.get("target_path") or ""),
                int(row.get("total_bytes") or 0),
                int(row.get("received_bytes") or 0),
                float(row.get("speed_bps") or 0.0),
                str(row.get("error") or ""),
                str(row.get("digest_expected") or ""),
                str(row.get("digest_actual") or ""),
                str(row.get("etag") or ""),
                str(row.get("install_id") or ""),
                cleanup_json,
                now,
                float(row.get("updated_at") or now),
            ),
        )

    def get(self, task_id: str) -> dict | None:
        return self._store.query_one("SELECT * FROM transfers WHERE id = ?", (task_id,))

    def list_tasks(self) -> list[dict]:
        return self._store.query(
            "SELECT * FROM transfers ORDER BY created_at DESC, id DESC"
        )

    def find_reusable(self, source_id: str, app_key: str, version: str) -> dict | None:
        return self._store.query_one(
            "SELECT * FROM transfers WHERE source_id = ? AND app_key = ? AND version = ? "
            "AND state NOT IN ('canceled', 'failed') ORDER BY created_at DESC LIMIT 1",
            (source_id, app_key, version),
        )

    def next_queued(self) -> dict | None:
        return self._store.query_one(
            "SELECT * FROM transfers WHERE state = 'queued' "
            "ORDER BY created_at ASC, id ASC LIMIT 1"
        )

    def claim_queued(self, task_id: str) -> bool:
        """条件把 queued 改成 downloading；并发暂停抢先改了状态就不启动线程。"""
        count = self._store.execute(
            "UPDATE transfers SET state = 'downloading', speed_bps = 0, updated_at = ? "
            "WHERE id = ? AND state = 'queued'",
            (time.time(), task_id),
        )
        return count > 0

    def update(self, task_id: str, **fields: Any) -> None:
        allowed = {key: value for key, value in fields.items() if key in _UPDATABLE}
        allowed["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        params = list(allowed.values())
        params.append(task_id)
        self._store.execute(
            f"UPDATE transfers SET {assignments} WHERE id = ?", params
        )

    def update_progress(
        self,
        task_id: str,
        *,
        received_bytes: int,
        total_bytes: int,
        speed_bps: float,
    ) -> bool:
        """只更新仍在 downloading 的任务，避免把暂停/取消状态覆盖回去。"""
        count = self._store.execute(
            "UPDATE transfers SET received_bytes = ?, total_bytes = ?, speed_bps = ?, updated_at = ? "
            "WHERE id = ? AND state = 'downloading'",
            (
                int(received_bytes),
                int(total_bytes),
                float(speed_bps),
                time.time(),
                task_id,
            ),
        )
        return count > 0

    def delete_clearable(
        self, ids: list[str], *, exclude_ids: list[str] | None = None
    ) -> int:
        """按 id 条件原子删除可清理的历史任务，返回实际删除条数。

        所有安全条件都写进同一条 DELETE 的 WHERE，避免「先查后删」窗口内状态
        被并发取消/清理改掉：
        - 空 id 列表直接返回 0，绝不退化成删全表；
        - 只删 completed / canceled；
        - `cleanup_paths_json` 必须已清空（空串或 `[]`），且 `error` 不是
          「清理未完成…」——取消后还没清理完的记录必须保留，否则会失去清理入口；
        - `exclude_ids` 是调用方内存中仍在进行的任务（例如 cancel 进行中、下载线程
          尚未退出），一并写进同一条件，避免删掉正在清理的记录。
        - 仅操作 transfers 表：安装记录（installs / active_installs）和磁盘文件
          一律不动。
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in ids or []:
            value = str(item or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            cleaned.append(value)
        if not cleaned:
            return 0

        excluded: list[str] = []
        excluded_seen: set[str] = set()
        for item in exclude_ids or []:
            value = str(item or "").strip()
            if not value or value in excluded_seen:
                continue
            excluded_seen.add(value)
            excluded.append(value)

        placeholders = ", ".join("?" for _ in cleaned)
        sql = (
            "DELETE FROM transfers "
            f"WHERE id IN ({placeholders}) "
            "AND state IN ('completed', 'canceled') "
            "AND (cleanup_paths_json IS NULL OR TRIM(cleanup_paths_json) IN ('', '[]')) "
            "AND (error IS NULL OR TRIM(error) NOT LIKE '清理未完成%')"
        )
        params: list[Any] = list(cleaned)
        if excluded:
            sql += f" AND id NOT IN ({', '.join('?' for _ in excluded)})"
            params.extend(excluded)
        return int(self._store.execute(sql, params))

    def decode_cleanup_paths(self, row: dict) -> list[str]:
        raw = row.get("cleanup_paths_json") or "[]"
        try:
            values = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(values, list):
            return []
        return [str(item) for item in values if str(item or "").strip()]


__all__ = ["TransferStore"]
