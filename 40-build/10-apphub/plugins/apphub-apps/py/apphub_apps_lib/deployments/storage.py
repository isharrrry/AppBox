"""部署模块的持久化访问对象：服务绑定（`bindings` 表）与安装记录只读查询。

绑定以监督器稳定 ID（`app-<app_id>-<bundle_service_id>`）为主键，记录来源
install_id、app_id、包内 service id、定义指纹与默认方式。`installs` 表属于应用
模块，这里仅做只读查询与卸载时清理记录（同库事务）。

实现放在 application 层（不直接依赖 sqlite3），由
`adapters/outbound/sqlite_catalog/deployment_store.py` 对外转出。
"""

from __future__ import annotations

import json
import time
from typing import Any, Iterable


class DeploymentStore:
    def __init__(self, store: Any) -> None:
        self._store = store

    # ------------------------------------------------------------- 安装记录（只读 + 卸载清理）

    def find_install(self, install_id: str) -> dict[str, Any] | None:
        return self._store.query_one("SELECT * FROM installs WHERE id = ?", (install_id,))

    def remove_install_record(self, install_id: str, app_id: str) -> None:
        """卸载后清理安装记录，并把 active_installs 指向其余版本（没有就清掉指向）。"""
        with self._store.transaction() as conn:
            conn.execute("DELETE FROM installs WHERE id = ?", (install_id,))
            row = conn.execute(
                "SELECT install_id FROM active_installs WHERE app_id = ?", (app_id,)
            ).fetchone()
            if row is not None and str(row["install_id"] or "") == install_id:
                remaining = conn.execute(
                    "SELECT id FROM installs WHERE app_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                    (app_id,),
                ).fetchone()
                if remaining is None:
                    conn.execute("DELETE FROM active_installs WHERE app_id = ?", (app_id,))
                else:
                    conn.execute(
                        "UPDATE active_installs SET install_id = ?, updated_at = ? WHERE app_id = ?",
                        (str(remaining["id"]), time.time(), app_id),
                    )
            # 一个版本不剩时把应用记录也删掉：否则应用页会出现 installs 为空、界面上
            # 没有任何按钮可点的「幽灵应用」，且没有删除入口。
            any_left = conn.execute(
                "SELECT id FROM installs WHERE app_id = ? LIMIT 1", (app_id,)
            ).fetchone()
            if any_left is None:
                conn.execute("DELETE FROM active_installs WHERE app_id = ?", (app_id,))
                conn.execute("DELETE FROM apps WHERE id = ?", (app_id,))

    # ------------------------------------------------------------- 长流程操作阶段
    # 卸载要跨「停进程 → 解绑并重载 → 删文件 → 清记录」多个提交点；每步先落阶段，
    # 中途崩溃后启动时能按阶段继续，而不是留下半解绑/半清理的中间态。

    def start_operation(self, op_id: str, kind: str, payload: dict, now: float) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                "INSERT INTO operations(id, kind, state, payload_json, error, created_at, updated_at) "
                "VALUES (?, ?, 'started', ?, '', ?, ?)",
                (op_id, kind, json.dumps(payload or {}, ensure_ascii=False), now, now),
            )

    def update_operation(
        self, op_id: str, state: str, *, error: str = "", now: float | None = None
    ) -> None:
        stamp = time.time() if now is None else float(now)
        self._store.execute(
            "UPDATE operations SET state = ?, error = ?, updated_at = ? WHERE id = ?",
            (state, str(error or ""), stamp, op_id),
        )

    def pending_operations(self, kind: str = "") -> list[dict[str, Any]]:
        if kind:
            return self._store.query(
                "SELECT * FROM operations WHERE kind = ? AND state NOT IN ('done', 'failed') "
                "ORDER BY created_at ASC",
                (kind,),
            )
        return self._store.query(
            "SELECT * FROM operations WHERE state NOT IN ('done', 'failed') ORDER BY created_at ASC"
        )

    # ------------------------------------------------------------- 绑定

    def list_bindings(self) -> list[dict[str, Any]]:
        return self._store.query(
            "SELECT * FROM bindings ORDER BY created_at ASC, service_id ASC"
        )

    def get_binding(self, service_id: str) -> dict[str, Any] | None:
        return self._store.query_one(
            "SELECT * FROM bindings WHERE service_id = ?", (service_id,)
        )

    def find_binding(self, install_id: str, bundle_service_id: str) -> dict[str, Any] | None:
        return self._store.query_one(
            "SELECT * FROM bindings WHERE install_id = ? AND bundle_service_id = ?",
            (install_id, bundle_service_id),
        )

    def bindings_for_install(self, install_id: str) -> list[dict[str, Any]]:
        return self._store.query(
            "SELECT * FROM bindings WHERE install_id = ? ORDER BY created_at ASC, service_id ASC",
            (install_id,),
        )

    def insert_binding(self, binding: dict[str, Any]) -> None:
        self.insert_bindings([binding])

    def insert_bindings(self, bindings: Iterable[dict[str, Any]]) -> None:
        rows = list(bindings)
        if not rows:
            return
        with self._store.transaction() as conn:
            for binding in rows:
                conn.execute(
                    """
                    INSERT INTO bindings
                        (service_id, install_id, app_id, bundle_service_id,
                         definition_fingerprint, mode, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(binding["service_id"]),
                        str(binding.get("install_id") or ""),
                        str(binding.get("app_id") or ""),
                        str(binding.get("bundle_service_id") or ""),
                        str(binding.get("definition_fingerprint") or ""),
                        str(binding.get("mode") or ""),
                        float(binding.get("created_at") or 0.0),
                        float(binding.get("updated_at") or binding.get("created_at") or 0.0),
                    ),
                )

    def delete_binding(self, service_id: str) -> int:
        return self._store.execute(
            "DELETE FROM bindings WHERE service_id = ?", (service_id,)
        )

    def restore_bindings(self, bindings: Iterable[dict[str, Any]]) -> None:
        """回滚用：原样插回删除/新增失败前的绑定行（已存在则忽略）。"""
        rows = list(bindings)
        if not rows:
            return
        with self._store.transaction() as conn:
            for binding in rows:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO bindings
                        (service_id, install_id, app_id, bundle_service_id,
                         definition_fingerprint, mode, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(binding["service_id"]),
                        str(binding.get("install_id") or ""),
                        str(binding.get("app_id") or ""),
                        str(binding.get("bundle_service_id") or ""),
                        str(binding.get("definition_fingerprint") or ""),
                        str(binding.get("mode") or ""),
                        float(binding.get("created_at") or 0.0),
                        float(binding.get("updated_at") or binding.get("created_at") or 0.0),
                    ),
                )
