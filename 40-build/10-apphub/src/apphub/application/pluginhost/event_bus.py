"""壳事件总线：单调 seq、订阅联动、EventLogProvider 桥与诊断环形缓冲（§4.4/§4.5）。"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable

logger = logging.getLogger("apphub.pluginhost.events")

DIAG_CAPACITY = 500


class EventBus:
    """线程安全事件分发器。

    `provider_resolver()` 返回当前生效的 `EventLogProvider`（无则 None）：
    - 有 provider：事件交给它的 `ingest`（替换事件存储后新事件只进新 provider）；
    - 无 provider：写入壳内置诊断环形缓冲（500 条）供插件管理页查看。
    """

    def __init__(
        self,
        provider_resolver: Callable[[], object | None] | None = None,
        *,
        diag_capacity: int = DIAG_CAPACITY,
    ) -> None:
        self._lock = threading.RLock()
        self._seq = 0
        self._diag: deque[dict] = deque(maxlen=diag_capacity)
        self._subs: dict[int, tuple[str, Callable[[dict], None]]] = {}
        self._sub_seq = 0
        self._provider_resolver = provider_resolver or (lambda: None)

    def set_provider_resolver(self, resolver: Callable[[], object | None]) -> None:
        self._provider_resolver = resolver

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def publish(
        self,
        *,
        kind: str,
        text: str,
        service_id: str = "",
        source: str = "",
        plugin_id: str = "",
        data: dict | None = None,
        level: str = "info",
    ) -> dict:
        with self._lock:
            self._seq += 1
            event = {
                "at": time.time(),
                "service_id": service_id or "",
                "kind": kind,
                "text": text,
                "source": source,
                "plugin_id": plugin_id,
                "seq": self._seq,
                "level": level or "info",
                "data": data if isinstance(data, dict) else {},
            }
            subscribers = list(self._subs.values())

        provider = None
        try:
            provider = self._provider_resolver()
        except Exception:  # noqa: BLE001 - 解析失败按无 provider 处理
            logger.warning("解析事件日志 provider 失败", exc_info=True)
        ingested = False
        if provider is not None:
            try:
                provider.ingest(dict(event))
                ingested = True
            except Exception:  # noqa: BLE001 - provider 异常不能拖垮发事件的一方
                logger.warning("EventLogProvider.ingest 失败，转入诊断缓冲", exc_info=True)
        if not ingested:
            with self._lock:
                self._diag.append(dict(event))

        for _owner, handler in subscribers:
            try:
                handler(dict(event))
            except Exception:  # noqa: BLE001
                logger.warning("事件订阅回调失败", exc_info=True)
        return event

    def subscribe(self, owner: str, handler: Callable[[dict], None]) -> int:
        with self._lock:
            self._sub_seq += 1
            sub_id = self._sub_seq
            self._subs[sub_id] = (owner, handler)
            return sub_id

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subs.pop(sub_id, None)

    def remove_owner(self, owner: str) -> None:
        with self._lock:
            for sub_id in [key for key, (who, _) in self._subs.items() if who == owner]:
                self._subs.pop(sub_id, None)

    def diagnostics(self, limit: int = 200) -> list[dict]:
        with self._lock:
            items = list(self._diag)
        return items[-limit:][::-1]


__all__ = ["EventBus", "DIAG_CAPACITY"]
