"""事件日志默认提供方：内存环形缓冲 + 可选 SQLite 持久化。

设计要点：
- 进程内环形缓冲容量由设置 `max_events` 动态决定（每次 ingest/query 都重新读设置）；
- 按 `seq` 去重：EventBus 单调 seq 被重放（订阅游标回退、重复投递）时直接忽略；
- 所有公开方法线程安全（RLock），SQLite 连接 `check_same_thread=False` 并有独立锁；
- `persist=true` 时写 `data_dir/events.sqlite3`，query 从库里读，启动时把最近
  `max_events` 条载入内存；`retention_days` 过期记录在 ingest/query 时顺带清理；
- 释放（close）后所有操作抛 6029，防止停用/卸载后的迟到调用继续改状态。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from apphub.plugin_sdk import CODE_PLUGIN_STATE, AppError

DEFAULT_MAX_EVENTS = 300
MIN_MAX_EVENTS = 100
MAX_MAX_EVENTS = 5000

DEFAULT_RETENTION_DAYS = 7
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 90

DEFAULT_AUTO_REFRESH = False
DEFAULT_REFRESH_INTERVAL_S = 3
MIN_REFRESH_INTERVAL_S = 2
MAX_REFRESH_INTERVAL_S = 60

DEFAULT_SETTINGS: dict[str, Any] = {
    "max_events": DEFAULT_MAX_EVENTS,
    "persist": False,
    "retention_days": DEFAULT_RETENTION_DAYS,
    "auto_refresh": DEFAULT_AUTO_REFRESH,
    "refresh_interval_s": DEFAULT_REFRESH_INTERVAL_S,
}

_DB_NAME = "events.sqlite3"
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    at REAL,
    service_id TEXT,
    kind TEXT,
    text TEXT,
    source TEXT,
    plugin_id TEXT,
    level TEXT,
    data_json TEXT
)
"""


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """转整数再夹紧；布尔值不当数字（bool 是 int 子类，必须单独排除）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, float):
            # NaN / Infinity 无法夹紧，直接回默认值。
            if value != value or value in (float("inf"), float("-inf")):
                return default
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
    return default


def normalize_settings(raw: Any) -> dict[str, Any]:
    """把 `ctx.get_settings()` 的原始字典补齐默认值并夹紧到契约范围。"""
    source = raw if isinstance(raw, dict) else {}
    return {
        "max_events": _as_int(
            source.get("max_events"), DEFAULT_MAX_EVENTS, MIN_MAX_EVENTS, MAX_MAX_EVENTS
        ),
        "persist": _as_bool(source.get("persist"), False),
        "retention_days": _as_int(
            source.get("retention_days"), DEFAULT_RETENTION_DAYS, MIN_RETENTION_DAYS, MAX_RETENTION_DAYS
        ),
        "auto_refresh": _as_bool(source.get("auto_refresh"), False),
        "refresh_interval_s": _as_int(
            source.get("refresh_interval_s"),
            DEFAULT_REFRESH_INTERVAL_S,
            MIN_REFRESH_INTERVAL_S,
            MAX_REFRESH_INTERVAL_S,
        ),
    }


class RingEventLog:
    """`EventLogProvider` 默认实现：内存环形缓冲 + 可选 SQLite。"""

    def __init__(
        self,
        *,
        data_dir: str | Path,
        settings_getter: Callable[[], dict] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._settings_getter = settings_getter or (lambda: {})
        self._lock = threading.RLock()  # 保护内存缓冲与去重集合
        self._db_lock = threading.RLock()  # 单独保护 sqlite 连接（check_same_thread=False）
        self._events: deque[dict] = deque()
        self._seqs: set[int] = set()
        # 无 seq 的事件用负数合成序号，避免和 EventBus 的正整数序号撞车。
        self._synthetic_seq = 0
        self._db_path = self._data_dir / _DB_NAME
        self._conn: sqlite3.Connection | None = None
        self._db_loaded = False
        self._closed = False

        settings = self._read_settings()
        if settings["persist"]:
            with self._lock:
                self._ensure_db_locked(settings["max_events"], load=True)

    # ---------------------------------------------------------- 设置与开关
    def _read_settings(self) -> dict[str, Any]:
        try:
            raw = self._settings_getter()
        except Exception:  # noqa: BLE001 - 设置不可读时退回默认值，不拖垮事件链路
            raw = {}
        return normalize_settings(raw)

    def _ensure_open(self) -> None:
        if self._closed:
            raise AppError(CODE_PLUGIN_STATE, "事件日志插件已释放，提供方不可用")

    # ---------------------------------------------------------- 事件归一化
    @staticmethod
    def _normalize_event(event: dict, seq: int) -> dict:
        raw_at = event.get("at")
        if isinstance(raw_at, bool) or not isinstance(raw_at, (int, float)):
            at = time.time()
        else:
            at = float(raw_at)
            if at != at or at in (float("inf"), float("-inf")):
                at = time.time()
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        return {
            "seq": int(seq),
            "at": at,
            "service_id": str(event.get("service_id") or ""),
            "kind": str(event.get("kind") or ""),
            "text": str(event.get("text") or ""),
            "source": str(event.get("source") or ""),
            "plugin_id": str(event.get("plugin_id") or ""),
            "level": str(event.get("level") or "info"),
            "data": dict(data),
        }

    @staticmethod
    def _dump_data(data: dict) -> str:
        try:
            return json.dumps(data, ensure_ascii=False, default=str, allow_nan=False)
        except (TypeError, ValueError):
            return "{}"

    @staticmethod
    def _row_to_event(row: tuple) -> dict:
        seq, at, service_id, kind, text, source, plugin_id, level, data_json = row
        try:
            data = json.loads(data_json) if data_json else {}
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        return {
            "seq": int(seq),
            "at": float(at or 0.0),
            "service_id": str(service_id or ""),
            "kind": str(kind or ""),
            "text": str(text or ""),
            "source": str(source or ""),
            "plugin_id": str(plugin_id or ""),
            "level": str(level or "info"),
            "data": data,
        }

    @staticmethod
    def _copy_event(event: dict) -> dict:
        copied = dict(event)
        copied["data"] = dict(event.get("data") or {})
        return copied

    # ---------------------------------------------------------- 内存缓冲
    def _trim_locked(self, max_events: int) -> None:
        while len(self._events) > max_events:
            removed = self._events.popleft()
            self._seqs.discard(int(removed.get("seq", 0)))

    def _add_memory_locked(self, event: dict) -> bool:
        seq = int(event["seq"])
        if seq in self._seqs:
            return False
        self._events.append(event)
        self._seqs.add(seq)
        return True

    @staticmethod
    def _matches(event: dict, *, service_id: str, source: str, kind: str, level: str, q: str) -> bool:
        if service_id and event.get("service_id") != service_id:
            return False
        if source and event.get("source") != source:
            return False
        if kind and event.get("kind") != kind:
            return False
        if level and event.get("level") != level:
            return False
        if q:
            needle = q.lower()
            haystacks = (
                str(event.get("text") or ""),
                str(event.get("source") or ""),
                str(event.get("kind") or ""),
                str(event.get("service_id") or ""),
            )
            if not any(needle in item.lower() for item in haystacks):
                return False
        return True

    # ---------------------------------------------------------- SQLite
    def _ensure_db_locked(self, max_events: int, *, load: bool = True) -> sqlite3.Connection:
        """打开连接（幂等）；首次打开时把最近 max_events 条载入内存。"""
        with self._db_lock:
            if self._conn is None:
                self._data_dir.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
                conn.execute(_CREATE_SQL)
                conn.commit()
                self._conn = conn
            conn = self._conn
            if load and not self._db_loaded:
                self._db_loaded = True
                # 运行中把 persist 从 false 切成 true 时，先把内存里已有事件补落库，
                # 否则 query 改读库会让刚发生的事件看起来凭空消失。
                if self._events:
                    for item in list(self._events):
                        conn.execute(
                            "INSERT OR IGNORE INTO events "
                            "(seq, at, service_id, kind, text, source, plugin_id, level, data_json) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                int(item["seq"]),
                                float(item["at"]),
                                item["service_id"],
                                item["kind"],
                                item["text"],
                                item["source"],
                                item["plugin_id"],
                                item["level"],
                                self._dump_data(item["data"]),
                            ),
                        )
                    conn.commit()
                rows = conn.execute(
                    "SELECT seq, at, service_id, kind, text, source, plugin_id, level, data_json "
                    "FROM events ORDER BY at DESC, seq DESC LIMIT ?",
                    (max(1, int(max_events)),),
                ).fetchall()
                # 按时间正序塞回环形缓冲，排序由 query 负责。
                for row in reversed(rows):
                    self._add_memory_locked(self._row_to_event(row))
                self._trim_locked(max(1, int(max_events)))
            return conn

    def _next_synthetic_seq_locked(self, conn: sqlite3.Connection | None) -> int:
        while True:
            self._synthetic_seq -= 1
            candidate = self._synthetic_seq
            if candidate in self._seqs:
                continue
            if conn is not None:
                with self._db_lock:
                    row = conn.execute(
                        "SELECT 1 FROM events WHERE seq = ? LIMIT 1", (candidate,)
                    ).fetchone()
                if row is not None:
                    continue
            return candidate

    def _cleanup_db_locked(self, conn: sqlite3.Connection, retention_days: int) -> None:
        cutoff = time.time() - max(1, int(retention_days)) * 86400
        with self._db_lock:
            conn.execute("DELETE FROM events WHERE at < ?", (cutoff,))
            conn.commit()

    def _insert_db_locked(
        self, conn: sqlite3.Connection, event: dict, retention_days: int
    ) -> bool:
        """写入数据库；重复 seq 被 `INSERT OR IGNORE` 忽略时返回 False。"""
        self._cleanup_db_locked(conn, retention_days)
        with self._db_lock:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO events "
                "(seq, at, service_id, kind, text, source, plugin_id, level, data_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(event["seq"]),
                    float(event["at"]),
                    event["service_id"],
                    event["kind"],
                    event["text"],
                    event["source"],
                    event["plugin_id"],
                    event["level"],
                    self._dump_data(event["data"]),
                ),
            )
            conn.commit()
            return int(cursor.rowcount or 0) > 0

    def _query_db_locked(
        self,
        conn: sqlite3.Connection,
        *,
        retention_days: int,
        service_id: str,
        source: str,
        kind: str,
        level: str,
        q: str,
        limit: int,
    ) -> list[dict]:
        self._cleanup_db_locked(conn, retention_days)
        if limit <= 0:
            return []
        where: list[str] = []
        params: list[Any] = []
        if service_id:
            where.append("service_id = ?")
            params.append(service_id)
        if source:
            where.append("source = ?")
            params.append(source)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if level:
            where.append("level = ?")
            params.append(level)
        if q:
            needle = q.lower()
            # instr 不走 LIKE 通配符，省去 %/_ 转义问题；lower() 处理 ASCII 大小写。
            where.append(
                "(instr(lower(COALESCE(text, '')), ?) > 0 OR instr(lower(COALESCE(source, '')), ?) > 0 "
                "OR instr(lower(COALESCE(kind, '')), ?) > 0 OR instr(lower(COALESCE(service_id, '')), ?) > 0)"
            )
            params.extend([needle, needle, needle, needle])
        where_sql = f"WHERE {' AND '.join(where)} " if where else ""
        sql = (
            "SELECT seq, at, service_id, kind, text, source, plugin_id, level, data_json "
            f"FROM events {where_sql}ORDER BY at DESC, seq DESC LIMIT ?"
        )
        params.append(int(limit))
        with self._db_lock:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_event(row) for row in rows]

    # ---------------------------------------------------------- 端口实现
    def ingest(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        with self._lock:
            self._ensure_open()
            settings = self._read_settings()
            max_events = settings["max_events"]
            self._trim_locked(max_events)

            raw_seq = event.get("seq")
            has_seq = isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
            if has_seq and int(raw_seq) in self._seqs:
                return  # 同一 seq 重放：忽略

            conn: sqlite3.Connection | None = None
            if settings["persist"]:
                conn = self._ensure_db_locked(max_events, load=True)

            seq = int(raw_seq) if has_seq else self._next_synthetic_seq_locked(conn)
            if seq in self._seqs:
                return
            record = self._normalize_event(event, seq)

            if conn is not None:
                if not self._insert_db_locked(conn, record, settings["retention_days"]):
                    return  # 库里已存在同 seq（例如重启后游标重放）

            self._add_memory_locked(record)
            self._trim_locked(max_events)

    def query(
        self,
        *,
        service_id: str = "",
        source: str = "",
        kind: str = "",
        level: str = "",
        q: str = "",
        limit: int = 80,
    ) -> list[dict]:
        with self._lock:
            self._ensure_open()
            settings = self._read_settings()
            max_events = settings["max_events"]
            filters = {
                "service_id": str(service_id or ""),
                "source": str(source or ""),
                "kind": str(kind or ""),
                "level": str(level or ""),
                "q": str(q or ""),
            }
            try:
                actual_limit = int(limit)
            except (TypeError, ValueError):
                actual_limit = 80
            if actual_limit < 0:
                actual_limit = 0

            if settings["persist"]:
                conn = self._ensure_db_locked(max_events, load=True)
                self._trim_locked(max_events)
                return self._query_db_locked(
                    conn,
                    retention_days=settings["retention_days"],
                    limit=actual_limit,
                    **filters,
                )

            self._trim_locked(max_events)
            matched = [
                event
                for event in self._events
                if self._matches(event, **filters)
            ]
            matched.sort(key=lambda item: (float(item.get("at") or 0.0), int(item.get("seq") or 0)), reverse=True)
            return [self._copy_event(item) for item in matched[:actual_limit]]

    def clear(self) -> int:
        with self._lock:
            self._ensure_open()
            settings = self._read_settings()
            memory_seqs = set(self._seqs)
            db_seqs: set[int] = set()
            if self._conn is not None or self._db_path.is_file():
                conn = self._ensure_db_locked(settings["max_events"], load=False)
                with self._db_lock:
                    rows = conn.execute("SELECT seq FROM events").fetchall()
                    db_seqs = {int(row[0]) for row in rows}
                    conn.execute("DELETE FROM events")
                    conn.commit()
            cleared = len(memory_seqs | db_seqs)
            self._events.clear()
            self._seqs.clear()
            self._synthetic_seq = 0
            return cleared

    # ---------------------------------------------------------- 生命周期
    def close(self) -> None:
        """释放连接与内存（幂等）；释放后任何读写都抛 6029。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            with self._db_lock:
                conn = self._conn
                self._conn = None
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
            self._events.clear()
            self._seqs.clear()

    @property
    def closed(self) -> bool:
        return self._closed


__all__ = [
    "RingEventLog",
    "normalize_settings",
    "DEFAULT_SETTINGS",
    "DEFAULT_MAX_EVENTS",
    "DEFAULT_RETENTION_DAYS",
    "DEFAULT_AUTO_REFRESH",
    "DEFAULT_REFRESH_INTERVAL_S",
]
