"""内存存储：条目运行态、事件流、看门狗记录。

本工具是单机开发辅助，不引数据库；进程一停状态即为空，所以清单（YAML）与
运行态（内存）分开存，只有清单值得进版本控制。
"""

import logging
import threading
import time
from collections import deque

from apphub.application.shared.models import RunState

logger = logging.getLogger("apphub.services.memory_store")

MAX_EVENTS = 300


class MemoryStore:
    """线程安全的小状态仓：HTTP 线程与看门狗线程共用。"""

    def __init__(self, *, clock=time.monotonic, event_listener=None) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, RunState] = {}
        self._events: deque[dict] = deque(maxlen=MAX_EVENTS)
        # 可选的事件出口（插件把它接到壳 EventBus）：在写完自身环形缓冲**之后**调用，
        # 监听方异常一律吞掉记 warning —— 发事件是旁路，不能拖垮起停动作本身。
        self._event_listener = event_listener

    # ------------------------------------------------------------- 运行态

    def state(self, service_id: str) -> RunState:
        with self._lock:
            return self._states.get(service_id) or RunState(service_id=service_id)

    def update(self, service_id: str, **fields) -> RunState:
        with self._lock:
            current = self._states.setdefault(service_id, RunState(service_id=service_id))
            for key, value in fields.items():
                setattr(current, key, value)
            return current

    def states(self) -> dict[str, RunState]:
        with self._lock:
            return dict(self._states)

    def drop(self, service_id: str) -> None:
        with self._lock:
            self._states.pop(service_id, None)

    # ------------------------------------------------------------- 事件

    def event(self, service_id: str, kind: str, text: str) -> None:
        """kind: start / stop / ready / exit / watchdog / error。"""
        with self._lock:
            self._events.append(
                {
                    "at": time.time(),
                    "service_id": service_id,
                    "kind": kind,
                    "text": text,
                }
            )
        listener = self._event_listener
        if listener is not None:
            try:
                listener(service_id, kind, text)
            except Exception:  # noqa: BLE001 - 监听方失败不影响服务操作
                logger.warning("条目事件监听回调失败（已忽略）", exc_info=True)

    def events(self, *, service_id: str = "", limit: int = 80) -> list[dict]:
        with self._lock:
            items = list(self._events)
        if service_id:
            items = [item for item in items if item["service_id"] == service_id]
        return items[-limit:][::-1]
