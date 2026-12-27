"""SQLite 目录库：统一连接、建表与事务封装。

业务模块各自写自己的 SQL（由对应模块的 store 适配器负责），这里只提供：
- 单连接 + RLock（控制台是单进程多线程，WAL 足够）；
- 一份稳定的表结构（全新建库，字段只增不改）；
- `transaction()` 上下文：写失败回滚，不允许半份状态。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
  id TEXT PRIMARY KEY,
  external_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT '',
  last_used_at REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS installs (
  id TEXT PRIMARY KEY,
  app_id TEXT NOT NULL,
  version TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'reference',      -- reference | managed
  install_path TEXT NOT NULL DEFAULT '',
  entry TEXT NOT NULL DEFAULT '',
  args_json TEXT NOT NULL DEFAULT '[]',
  category TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  risk TEXT NOT NULL DEFAULT '',                 -- verified | unverified | reference
  manifest_json TEXT NOT NULL DEFAULT '',        -- 原始文件清单（保护用户数据）
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_installs_app ON installs(app_id);

CREATE TABLE IF NOT EXISTS active_installs (
  app_id TEXT PRIMARY KEY,
  install_id TEXT NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  protocol TEXT NOT NULL DEFAULT 'appbox',      -- appbox | native | dingtalk
  is_public INTEGER NOT NULL DEFAULT 0,
  read_token_ref TEXT NOT NULL DEFAULT '',
  write_token_ref TEXT NOT NULL DEFAULT '',
  has_write INTEGER NOT NULL DEFAULT 0,
  auth_id TEXT NOT NULL DEFAULT '',             -- dingtalk：钉钉授权账号 ID
  space_id TEXT NOT NULL DEFAULT '',            -- dingtalk：钉盘空间 ID
  space_type TEXT NOT NULL DEFAULT '',          -- dingtalk：空间类型（mySpace/orgSpace/myWikiSpace/orgWikiSpace；空=旧数据按钉盘）
  space_name TEXT NOT NULL DEFAULT '',          -- dingtalk：空间显示名
  root_folder_id TEXT NOT NULL DEFAULT '',      -- dingtalk：空间根目录 nodeId
  folder_id TEXT NOT NULL DEFAULT '',           -- dingtalk：仓库源根目录 nodeId（空=空间根）
  folder_path TEXT NOT NULL DEFAULT '',         -- dingtalk：空间内相对路径（展示用）
  scan_depth INTEGER NOT NULL DEFAULT 3,        -- dingtalk：递归扫描层数（1=仅当前层）
  enabled INTEGER NOT NULL DEFAULT 1,
  last_ok_at REAL,
  last_error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS source_catalog (
  source_id TEXT NOT NULL,
  app_key TEXT NOT NULL,
  version TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  init_file TEXT NOT NULL DEFAULT '',
  item_type INTEGER NOT NULL DEFAULT 0,
  size_text TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}',
  updated_at REAL NOT NULL,
  PRIMARY KEY (source_id, app_key, version)
);

CREATE TABLE IF NOT EXISTS source_meta (
  source_id TEXT PRIMARY KEY,
  fetched_at REAL,
  etag TEXT NOT NULL DEFAULT '',
  last_modified TEXT NOT NULL DEFAULT '',
  content_sha TEXT NOT NULL DEFAULT '',
  entry_count INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS transfers (
  id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL DEFAULT '',
  app_key TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'download',        -- download | upload
  state TEXT NOT NULL DEFAULT 'queued',
  part_path TEXT NOT NULL DEFAULT '',
  target_path TEXT NOT NULL DEFAULT '',
  total_bytes INTEGER NOT NULL DEFAULT 0,
  received_bytes INTEGER NOT NULL DEFAULT 0,
  speed_bps REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  digest_expected TEXT NOT NULL DEFAULT '',
  digest_actual TEXT NOT NULL DEFAULT '',
  etag TEXT NOT NULL DEFAULT '',
  install_id TEXT NOT NULL DEFAULT '',
  cleanup_paths_json TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS published (
  id TEXT PRIMARY KEY,
  install_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  entry TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  filename TEXT NOT NULL DEFAULT '',
  manifest_json TEXT NOT NULL DEFAULT '{}',
  visible INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  deleted_at REAL
);

CREATE TABLE IF NOT EXISTS shares (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL DEFAULT '',
  token_hash TEXT NOT NULL DEFAULT '',
  token_prefix TEXT NOT NULL DEFAULT '',
  permission TEXT NOT NULL DEFAULT 'read',      -- read | write
  scopes_json TEXT NOT NULL DEFAULT '[]',
  expires_at REAL,
  revoked_at REAL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS resource_server_settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  enabled INTEGER NOT NULL DEFAULT 0,
  bind_host TEXT NOT NULL DEFAULT '0.0.0.0',
  bind_port INTEGER NOT NULL DEFAULT 7500,
  allow_upload INTEGER NOT NULL DEFAULT 0,
  public_url TEXT NOT NULL DEFAULT '',
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS bindings (
  service_id TEXT PRIMARY KEY,
  install_id TEXT NOT NULL DEFAULT '',
  app_id TEXT NOT NULL DEFAULT '',
  bundle_service_id TEXT NOT NULL DEFAULT '',
  definition_fingerprint TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
"""


class SqliteStore:
    """线程安全的单连接 SQLite 封装。测试可以直接传临时路径。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            # 旧库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加新列。
            columns = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(resource_server_settings)").fetchall()
            }
            if "public_url" not in columns:
                self._conn.execute(
                    "ALTER TABLE resource_server_settings ADD COLUMN public_url TEXT NOT NULL DEFAULT ''"
                )
            app_columns = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(apps)").fetchall()
            }
            if "last_used_at" not in app_columns:
                self._conn.execute(
                    "ALTER TABLE apps ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0"
                )
            # 钉盘仓库源的扩展列（只增不改，旧库自动补列）。
            source_columns = {
                str(row[1])
                for row in self._conn.execute("PRAGMA table_info(sources)").fetchall()
            }
            for column, ddl in (
                ("auth_id", "TEXT NOT NULL DEFAULT ''"),
                ("space_id", "TEXT NOT NULL DEFAULT ''"),
                ("space_type", "TEXT NOT NULL DEFAULT ''"),
                ("space_name", "TEXT NOT NULL DEFAULT ''"),
                ("root_folder_id", "TEXT NOT NULL DEFAULT ''"),
                ("folder_id", "TEXT NOT NULL DEFAULT ''"),
                ("folder_path", "TEXT NOT NULL DEFAULT ''"),
                ("scan_depth", "INTEGER NOT NULL DEFAULT 3"),
            ):
                if column not in source_columns:
                    self._conn.execute(f"ALTER TABLE sources ADD COLUMN {column} {ddl}")
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def query_one(self, sql: str, params: tuple | list = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()
