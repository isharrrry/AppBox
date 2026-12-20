"""发布模块的持久化访问对象：发布记录、分享凭证与资源服务设置。

表结构由 `store.py` 统一建（`published`、`shares`、`resource_server_settings`），
本文件只负责具体 SQL 与行 <-> 模型转换。`installs` / `sources` 表属于应用与仓库模块，
发布与部署只需要只读查询（按 install_id 找安装路径、按 source_id 找推送目标）。

实现放在 application 层（不直接依赖 sqlite3），由
`adapters/outbound/sqlite_catalog/publishing_store.py` 对外转出，保证依赖方向门禁。
"""

from __future__ import annotations

import json
import time
from typing import Any

from apphub_apps_lib.publishing.model import PublishedItem, Share, ResourceServerSettings


class PublishingStore:
    def __init__(self, store: Any) -> None:
        self._store = store

    # ------------------------------------------------------------- 资源服务设置

    def get_settings(self) -> ResourceServerSettings:
        row = self._store.query_one("SELECT * FROM resource_server_settings WHERE id = 1")
        return ResourceServerSettings.from_row(row)

    def save_settings(
        self,
        *,
        enabled: bool,
        bind_host: str,
        bind_port: int,
        allow_upload: bool,
        public_url: str = "",
        updated_at: float | None = None,
    ) -> ResourceServerSettings:
        stamp = time.time() if updated_at is None else float(updated_at)
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO resource_server_settings
                    (id, enabled, bind_host, bind_port, allow_upload, public_url, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    enabled = excluded.enabled,
                    bind_host = excluded.bind_host,
                    bind_port = excluded.bind_port,
                    allow_upload = excluded.allow_upload,
                    public_url = excluded.public_url,
                    updated_at = excluded.updated_at
                """,
                (
                    1 if enabled else 0,
                    bind_host,
                    int(bind_port),
                    1 if allow_upload else 0,
                    str(public_url or ""),
                    stamp,
                ),
            )
        return self.get_settings()

    # ------------------------------------------------------------- 发布记录

    def insert_published(self, item: PublishedItem) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO published
                    (id, install_id, name, version, category, description, entry,
                     digest, size_bytes, filename, manifest_json, visible, created_at, deleted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.install_id,
                    item.name,
                    item.version,
                    item.category,
                    item.description,
                    item.entry,
                    item.digest,
                    int(item.size_bytes),
                    item.filename,
                    item.manifest_json,
                    1 if item.visible else 0,
                    item.created_at,
                    item.deleted_at,
                ),
            )

    def get_published(self, item_id: str) -> PublishedItem | None:
        row = self._store.query_one("SELECT * FROM published WHERE id = ?", (item_id,))
        return PublishedItem.from_row(row) if row else None

    def list_published(
        self, *, include_deleted: bool = False, visible_only: bool = False
    ) -> list[PublishedItem]:
        clauses: list[str] = []
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if visible_only:
            clauses.append("visible = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._store.query(
            f"SELECT * FROM published {where} ORDER BY created_at DESC, id DESC"
        )
        return [PublishedItem.from_row(row) for row in rows]

    def find_active_by_digest(self, digest: str) -> list[PublishedItem]:
        """同一快照摘要可能被多个发布项引用（例如从不同安装发布同一内容）。"""
        rows = self._store.query(
            "SELECT * FROM published WHERE digest = ? AND deleted_at IS NULL",
            (digest,),
        )
        return [PublishedItem.from_row(row) for row in rows]

    def find_active_by_app_version(self, app_key: str, version: str) -> list[PublishedItem]:
        """按 app_key + version 查未删除记录。

        表里没有 app_key 列（Schema 冻结，字段只增不改），app_key 记在
        `manifest_json` 里；先按 version 缩小范围，再在 Python 里精确过滤。
        """
        rows = self._store.query(
            "SELECT * FROM published WHERE version = ? AND deleted_at IS NULL",
            (version,),
        )
        items = [PublishedItem.from_row(row) for row in rows]
        return [item for item in items if item.app_key == app_key]

    def mark_published_deleted(self, item_id: str, deleted_at: float) -> int:
        return self._store.execute(
            "UPDATE published SET visible = 0, deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (deleted_at, item_id),
        )

    # ------------------------------------------------------------- 分享凭证

    def insert_share(self, share: Share) -> None:
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO shares
                    (id, label, token_hash, token_prefix, permission, scopes_json,
                     expires_at, revoked_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    share.id,
                    share.label,
                    share.token_hash,
                    share.token_prefix,
                    share.permission,
                    json.dumps(list(share.scopes), ensure_ascii=False),
                    share.expires_at,
                    share.revoked_at,
                    share.created_at,
                ),
            )

    def list_shares(self) -> list[Share]:
        rows = self._store.query("SELECT * FROM shares ORDER BY created_at DESC, id DESC")
        return [Share.from_row(row) for row in rows]

    def get_share(self, share_id: str) -> Share | None:
        row = self._store.query_one("SELECT * FROM shares WHERE id = ?", (share_id,))
        return Share.from_row(row) if row else None

    def find_share_by_hash(self, token_hash: str) -> Share | None:
        row = self._store.query_one(
            "SELECT * FROM shares WHERE token_hash = ?", (token_hash,)
        )
        return Share.from_row(row) if row else None

    def revoke_share(self, share_id: str, revoked_at: float) -> int:
        return self._store.execute(
            "UPDATE shares SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (revoked_at, share_id),
        )

    # ------------------------------------------------------------- 只读跨模块查询

    def find_install(self, install_id: str) -> dict[str, Any] | None:
        return self._store.query_one(
            "SELECT * FROM installs WHERE id = ?", (install_id,)
        )

    def find_app(self, app_id: str) -> dict[str, Any] | None:
        return self._store.query_one(
            "SELECT * FROM apps WHERE id = ?", (app_id,)
        )

    def find_source(self, source_id: str) -> dict[str, Any] | None:
        return self._store.query_one(
            "SELECT * FROM sources WHERE id = ?", (source_id,)
        )
