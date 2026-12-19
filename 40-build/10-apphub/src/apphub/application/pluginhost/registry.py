"""OwnerRegistry 与路由/服务/阶段/租约/线程生命周期记账（§4.3/§4.4/§4.5）。"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from apphub.application.pluginhost import model as M
from apphub.application.shared.errors import (
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_IN_USE,
    AppError,
)
logger = logging.getLogger("apphub.pluginhost.registry")


class RouteRegistry:
    """`prefix -> (APIRouter, owner)`；同一 prefix 只允许一个 router。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._routes: dict[str, tuple[Any, str]] = {}

    def bind(self, prefix: str, router: Any, owner: str) -> None:
        with self._lock:
            existing = self._routes.get(prefix)
            if existing is not None:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"HTTP 前缀 {prefix} 已被 {existing[1]} 绑定，{owner} 不得重复绑定",
                    field="prefix",
                )
            self._routes[prefix] = (router, owner)

    def get(self, prefix: str) -> tuple[Any, str] | None:
        with self._lock:
            return self._routes.get(prefix)

    def owner_of(self, prefix: str) -> str:
        entry = self.get(prefix)
        return entry[1] if entry else ""

    def unbind_owner(self, owner: str) -> None:
        with self._lock:
            for prefix in [key for key, (_router, who) in self._routes.items() if who == owner]:
                self._routes.pop(prefix, None)

    def all_prefixes(self) -> dict[str, str]:
        with self._lock:
            return {prefix: owner for prefix, (_router, owner) in self._routes.items()}


@dataclass
class ServiceEntry:
    name: str
    obj: Any
    owner: str
    priority: int = 0


class ServiceRegistry:
    """命名服务多实现解析：显式 preferred > priority 高者 > plugin_id 字典序。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_name: dict[str, list[ServiceEntry]] = {}
        self._preferred: dict[str, str] = {}
        self._priorities: dict[str, int] = {}

    def set_owner_priority(self, owner: str, priority: int) -> None:
        with self._lock:
            self._priorities[owner] = int(priority)

    def set_preferred(self, mapping: dict[str, str] | None) -> None:
        with self._lock:
            self._preferred = {str(k): str(v) for k, v in (mapping or {}).items() if v}

    def preferred_map(self) -> dict[str, str]:
        with self._lock:
            return dict(self._preferred)

    def register(self, name: str, obj: Any, owner: str, priority: int | None = None) -> ServiceEntry:
        if not isinstance(name, str) or not name.strip():
            raise AppError(CODE_PLUGIN_CONFLICT, "服务名不能为空", field="name")
        with self._lock:
            actual_priority = self._priorities.get(owner, 0) if priority is None else int(priority)
            entries = self._by_name.setdefault(name, [])
            for existing in entries:
                if existing.owner == owner:
                    raise AppError(
                        CODE_PLUGIN_CONFLICT,
                        f"插件 {owner} 重复注册服务 {name}",
                        field="name",
                    )
            entry = ServiceEntry(name=name, obj=obj, owner=owner, priority=actual_priority)
            entries.append(entry)
            return entry

    def resolve(self, name: str) -> ServiceEntry | None:
        with self._lock:
            entries = list(self._by_name.get(name, []))
            if not entries:
                return None
            wanted = self._preferred.get(name)
            if wanted:
                for entry in entries:
                    if entry.owner == wanted:
                        return entry
            entries.sort(key=lambda item: (-item.priority, item.owner))
            return entries[0]

    def get(self, name: str, default: Any = None) -> Any:
        entry = self.resolve(name)
        return entry.obj if entry is not None else default

    def has(self, name: str) -> bool:
        return self.resolve(name) is not None

    def owners_of(self, name: str) -> list[str]:
        with self._lock:
            return [entry.owner for entry in self._by_name.get(name, [])]

    def unregister_owner(self, owner: str) -> None:
        with self._lock:
            for name in list(self._by_name):
                remaining = [entry for entry in self._by_name[name] if entry.owner != owner]
                if remaining:
                    self._by_name[name] = remaining
                else:
                    self._by_name.pop(name, None)


@dataclass
class PhaseCallback:
    owner: str
    phase: str
    order: float
    callback: Callable[[], Any]
    seq: int = 0


class OwnerRegistry:
    """按插件 owner 统一记账与强制回收。

    任何注册都记在这里；`dispose_owner` 先执行插件自己的 dispose / on_dispose（预算 2s），
    再强制撤掉全部注册项（路由、服务、能力、槽位、事件订阅、阶段回调、租约、线程登记）。
    """

    def __init__(
        self,
        *,
        routes: RouteRegistry,
        services: ServiceRegistry,
        capabilities,
        slots,
        event_bus,
        owner_priorities: dict[str, int] | None = None,
    ) -> None:
        self.routes = routes
        self.services = services
        self.capabilities = capabilities
        self.slots = slots
        self.event_bus = event_bus
        self._lock = threading.RLock()
        self._leases: dict[str, dict[str, str]] = {}
        self._phases: dict[str, list[PhaseCallback]] = {}
        self._disposers: dict[str, list[Callable[[], Any]]] = {}
        self._threads: dict[str, list[threading.Thread]] = {}
        self._subscriptions: dict[str, list[int]] = {}
        self._phase_seq = 0
        self._lease_seq = 0
        self._priorities = dict(owner_priorities or {"apphub-services": 10, "apphub-events": 10, "apphub-resource": 10, "apphub-notes": 10, "apphub-apps": 10, "apphub-theme": 10})
        for owner, priority in self._priorities.items():
            services.set_owner_priority(owner, priority)

    # ---------------------------------------------------------- 注册
    def register_router(self, owner: str, prefix: str, router: Any) -> None:
        self.routes.bind(prefix, router, owner)

    def register_service(self, owner: str, name: str, obj: Any, priority: int | None = None) -> None:
        self.services.register(name, obj, owner, priority)

    def register_capability(self, owner: str, definition: dict, handler: Callable[[dict], Any]) -> str:
        entry = self.capabilities.register(owner, definition, handler)
        return entry.fqn

    def apply_slot(self, owner: str, contribution: M.SlotContribution) -> bool:
        return self.slots.apply(owner, contribution)

    def subscribe(self, owner: str, handler: Callable[[dict], Any]) -> int:
        sub_id = self.event_bus.subscribe(owner, handler)
        with self._lock:
            self._subscriptions.setdefault(owner, []).append(sub_id)
        return sub_id

    def on_phase(self, owner: str, phase: str, callback: Callable[[], Any], order: float = 0) -> None:
        if phase not in M.PHASES:
            raise AppError(CODE_PLUGIN_CONFLICT, f"未知启动阶段：{phase}（只能是 {'/'.join(M.PHASES)}）", field="phase")
        if not callable(callback):
            raise AppError(CODE_PLUGIN_CONFLICT, "on_phase 回调必须可调用", field="callback")
        with self._lock:
            self._phase_seq += 1
            self._phases.setdefault(owner, []).append(
                PhaseCallback(owner=owner, phase=phase, order=float(order), callback=callback, seq=self._phase_seq)
            )

    def on_dispose(self, owner: str, callback: Callable[[], Any]) -> None:
        if not callable(callback):
            raise AppError(CODE_PLUGIN_CONFLICT, "on_dispose 回调必须可调用", field="callback")
        with self._lock:
            self._disposers.setdefault(owner, []).append(callback)

    def spawn_thread(self, owner: str, fn: Callable, *args, **kwargs) -> threading.Thread:
        if not callable(fn):
            raise AppError(CODE_PLUGIN_CONFLICT, "spawn_thread 需要可调用对象", field="fn")
        name = kwargs.pop("name", f"plugin-{owner}")
        thread = threading.Thread(target=fn, args=args, kwargs=kwargs, name=name, daemon=True)
        with self._lock:
            self._threads.setdefault(owner, []).append(thread)
        thread.start()
        return thread

    def acquire_lease(self, owner: str, reason: str) -> str:
        with self._lock:
            self._lease_seq += 1
            lease_id = f"lease-{self._lease_seq}-{secrets.token_hex(3)}"
            self._leases.setdefault(owner, {})[lease_id] = str(reason or "未说明原因")
            return lease_id

    def release_lease(self, owner: str, lease_id: str) -> bool:
        with self._lock:
            bucket = self._leases.get(owner)
            if not bucket or lease_id not in bucket:
                return False
            bucket.pop(lease_id, None)
            if not bucket:
                self._leases.pop(owner, None)
            return True

    def active_leases(self, owner: str) -> list[dict]:
        with self._lock:
            return [{"lease_id": lid, "reason": reason} for lid, reason in self._leases.get(owner, {}).items()]

    def assert_not_in_use(self, owner: str, *, dependents: list[str] | None = None) -> None:
        reasons: list[str] = []
        if dependents:
            reasons.append(f"被已启用插件依赖：{', '.join(sorted(dependents))}")
        for lease in self.active_leases(owner):
            reasons.append(f"活跃租约 {lease['lease_id']}：{lease['reason']}")
        if reasons:
            raise AppError(
                CODE_PLUGIN_IN_USE,
                f"插件 {owner} 正在使用中，不能停用/卸载/重载：{'；'.join(reasons)}",
            )

    def phase_callbacks(self, phase: str) -> list[PhaseCallback]:
        with self._lock:
            callbacks = [item for items in self._phases.values() for item in items if item.phase == phase]
        callbacks.sort(key=lambda item: (item.order, item.owner, item.seq))
        return callbacks

    def thread_count(self, owner: str) -> int:
        with self._lock:
            return len(self._threads.get(owner, []))

    # ---------------------------------------------------------- 回收
    def dispose_owner(
        self,
        owner: str,
        *,
        plugin_dispose: Callable[[], Any] | None = None,
        budget: float = 2.0,
    ) -> list[str]:
        """执行 dispose 并强制清空该 owner 的全部注册项；返回过程中的告警列表。"""
        warnings: list[str] = []
        deadline = time.monotonic() + max(0.1, float(budget))
        if callable(plugin_dispose):
            try:
                plugin_dispose()
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"dispose 回调异常：{exc}")
                logger.warning("插件 %s dispose 异常", owner, exc_info=True)
        with self._lock:
            callbacks = list(reversed(self._disposers.pop(owner, [])))
        for callback in callbacks:
            if time.monotonic() > deadline:
                warnings.append("on_dispose 超出 2s 预算，剩余回调已放弃")
                break
            try:
                callback()
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"on_dispose 回调异常：{exc}")
                logger.warning("插件 %s on_dispose 异常", owner, exc_info=True)
        # 强制回收（不依赖插件自觉反注册）
        try:
            self.routes.unbind_owner(owner)
        except Exception:  # noqa: BLE001
            logger.warning("清理路由失败", exc_info=True)
        self.services.unregister_owner(owner)
        self.capabilities.unregister_owner(owner)
        self.slots.remove_owner(owner)
        self.event_bus.remove_owner(owner)
        with self._lock:
            self._phases.pop(owner, None)
            self._subscriptions.pop(owner, None)
            self._leases.pop(owner, None)
            threads = self._threads.pop(owner, [])
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive() and remaining > 0:
                thread.join(timeout=min(0.25, remaining))
            if thread.is_alive():
                warnings.append(f"后台线程 {thread.name} 仍在运行（daemon 线程，无法强杀）")
        return warnings


__all__ = ["RouteRegistry", "ServiceRegistry", "ServiceEntry", "OwnerRegistry", "PhaseCallback"]
