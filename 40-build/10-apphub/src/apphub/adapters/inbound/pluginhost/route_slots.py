"""插件路由槽：`SlotPrefixRoute` 分发器与 `RouteSlotRegistry`（计划 §4.6）。

为什么不用 Starlette 的 `Mount`：
1. `Mount` 在请求路径缺少尾斜杠时会触发 `Router.redirect_slashes`，回 307 HTML
   跳转；部署脚本/前端只认统一 envelope，会把 307 误当成成功或失败。
2. `Mount` 会改写 `root_path` 与 `path`，子路由拿到的 `request.url` 会丢前缀。

这里改用继承 `BaseRoute` 的前缀路由：
- `matches()` 对「精确等于前缀」也返回 `Match.FULL`，因此 Router 不会走到
  redirect_slashes 分支，绝不产生 307；
- 真正匹配子路由时按计划里的「构造 C」把 `root_path` 改为 `root_path + prefix`，
  把 `path` 改为 `new_root + cand`，让子 `APIRouter` 的相对路径正则照常工作，
  同时 `request.url` 保留完整前缀、`query_string` 原样不动。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any, Iterable, Mapping

from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Match, Mount

from apphub.application.shared.envelope import envelope
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_NOT_FOUND,
    CODE_PLUGIN_API_VERSION,
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_NOT_ENABLED,
    CODE_PLUGIN_NOT_FOUND,
    CODE_PLUGIN_STATE,
    AppError,
)

# 官方槽前缀静态表（与契约 §2 / 计划 §4.6 逐项一致）。
# 键是插件 id（owner），值是它独占的 HTTP 前缀；官方插件只能绑定分给自己的前缀。
OFFICIAL_SLOT_PREFIXES: dict[str, tuple[str, ...]] = {
    "apphub-services": (
        "/api/services",
        "/api/ports",
        "/api/groups",
        "/api/tick",
        "/api/config",
        "/api/admin/services",
        "/api/legends",
    ),
    "apphub-resource": ("/api/resource",),
    "apphub-notes": ("/api/notes",),
    "apphub-apps": ("/api/apps", "/api/repositories", "/api/transfers", "/api/publishing"),
}

# 所有官方前缀的扁平列表，供启动时一次性挂载 SlotPrefixRoute。
ALL_OFFICIAL_PREFIXES: tuple[str, ...] = tuple(
    prefix for prefixes in OFFICIAL_SLOT_PREFIXES.values() for prefix in prefixes
)

# 反向索引：前缀 -> 静态归属插件 id。未绑定时也要用它查询属主运行态以区分 6028/6025。
_OFFICIAL_PREFIX_OWNER: dict[str, str] = {
    prefix: owner for owner, prefixes in OFFICIAL_SLOT_PREFIXES.items() for prefix in prefixes
}

EXT_SLOT_PREFIX = "/api/ext"
EXT_SLOT_KEY = "ext"


def _normalize_prefix(prefix: str) -> str:
    """统一前缀写法：必须以 / 开头、去掉尾部斜杠（根路径除外）。"""
    text = str(prefix or "").strip()
    if not text.startswith("/"):
        raise AppError(CODE_PLUGIN_CONFLICT, f"路由前缀必须以 / 开头：{prefix!r}", field="prefix")
    normalized = text.rstrip("/")
    return normalized or "/"


class RouteSlotRegistry:
    """运行期槽位路由表：`prefix -> (router, owner)`，运行期只改这里不改 app.routes。

    同时实现了内核 `RouteRegistry` 的同名接口（`bind/get/owner_of/unbind_owner/all_prefixes`），
    因此组合根可以直接把它当作 `OwnerRegistry(routes=...)` 的路由表：
    - `bind("/api/services", router, "apphub-services")` 会自动走官方槽校验；
    - `bind("/api/ext/<pluginId>", router, "<pluginId>")` 会自动登记到第三方槽。
    这样插件通过 `ctx.register_router()` 注册的路由与禁用/卸载时的 `dispose_owner`
    清理都会自然落到同一张表里。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._official: dict[str, tuple[Any, str]] = {}
        self._ext: dict[str, tuple[Any, str]] = {}

    # ---------------------------------------------------------- 绑定（槽位语义）
    def bind_official(self, prefix: str, router: Any, owner: str) -> None:
        """绑定官方槽。官方前缀只能由静态表里的 owner 绑定，否则 6030。"""
        normalized = _normalize_prefix(prefix)
        expected = _OFFICIAL_PREFIX_OWNER.get(normalized)
        if expected is None:
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"前缀 {normalized} 不是官方槽位前缀，第三方请使用 {EXT_SLOT_PREFIX}/<pluginId>",
                field="prefix",
            )
        if str(owner or "") != expected:
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"官方槽 {normalized} 只允许归属插件 {expected} 绑定，{owner} 无权绑定",
                field="prefix",
            )
        if router is None:
            raise AppError(CODE_PLUGIN_CONFLICT, f"绑定槽位 {normalized} 时 router 不能为空", field="router")
        with self._lock:
            existing = self._official.get(normalized)
            if existing is not None:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"官方槽 {normalized} 已被插件 {existing[1]} 绑定，{owner} 不得重复绑定（如需重载请先 unregister）",
                    field="prefix",
                )
            self._official[normalized] = (router, owner)

    def bind_ext(self, plugin_id: str, router: Any, owner: str) -> None:
        """绑定第三方槽 `/api/ext/<pluginId>`。"""
        pid = str(plugin_id or "").strip()
        if not pid or "/" in pid or "\\" in pid or pid in (".", ".."):
            raise AppError(CODE_PLUGIN_CONFLICT, f"非法的第三方插件 id：{plugin_id!r}", field="plugin_id")
        if router is None:
            raise AppError(CODE_PLUGIN_CONFLICT, f"绑定第三方槽 {pid} 时 router 不能为空", field="router")
        with self._lock:
            existing = self._ext.get(pid)
            if existing is not None:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"第三方槽 {EXT_SLOT_PREFIX}/{pid} 已被插件 {existing[1]} 绑定，{owner} 不得重复绑定（如需重载请先 unregister）",
                    field="prefix",
                )
            self._ext[pid] = (router, owner)

    # ---------------------------------------------------------- 查询
    def get_official(self, prefix: str) -> Any:
        """返回当前绑定在该官方前缀上的 router；未绑定返回 None。"""
        try:
            normalized = _normalize_prefix(prefix)
        except AppError:
            return None
        with self._lock:
            entry = self._official.get(normalized)
        return entry[0] if entry is not None else None

    def get_ext(self, plugin_id: str) -> Any:
        """返回第三方插件绑定在 `/api/ext/<pluginId>` 上的 router；未绑定返回 None。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return None
        with self._lock:
            entry = self._ext.get(pid)
        return entry[0] if entry is not None else None

    def official_owner(self, prefix: str) -> str:
        """该官方前缀的静态归属插件 id（即使当前未绑定也能查到）。"""
        try:
            normalized = _normalize_prefix(prefix)
        except AppError:
            return ""
        return _OFFICIAL_PREFIX_OWNER.get(normalized, "")

    def bound_official_owner(self, prefix: str) -> str:
        try:
            normalized = _normalize_prefix(prefix)
        except AppError:
            return ""
        with self._lock:
            entry = self._official.get(normalized)
        return entry[1] if entry is not None else ""

    # ---------------------------------------------------------- RouteRegistry 兼容接口
    def bind(self, prefix: str, router: Any, owner: str) -> None:
        """兼容 `RouteRegistry.bind`：按前缀形态自动分派到官方槽或第三方槽。"""
        normalized = _normalize_prefix(prefix)
        if normalized.startswith(EXT_SLOT_PREFIX + "/"):
            plugin_id = normalized[len(EXT_SLOT_PREFIX) + 1 :]
            if not plugin_id or "/" in plugin_id:
                raise AppError(
                    CODE_PLUGIN_CONFLICT,
                    f"第三方路由前缀只能是 {EXT_SLOT_PREFIX}/<pluginId>：{prefix}",
                    field="prefix",
                )
            self.bind_ext(plugin_id, router, owner)
            return
        if normalized == EXT_SLOT_PREFIX:
            raise AppError(
                CODE_PLUGIN_CONFLICT,
                f"插件不得绑定公共槽前缀 {EXT_SLOT_PREFIX}，请使用 {EXT_SLOT_PREFIX}/<pluginId>",
                field="prefix",
            )
        self.bind_official(normalized, router, owner)

    def get(self, prefix: str) -> tuple[Any, str] | None:
        """兼容 `RouteRegistry.get`：返回 `(router, owner)` 或 None。"""
        try:
            normalized = _normalize_prefix(prefix)
        except AppError:
            return None
        with self._lock:
            if normalized.startswith(EXT_SLOT_PREFIX + "/"):
                return self._ext.get(normalized[len(EXT_SLOT_PREFIX) + 1 :])
            return self._official.get(normalized)

    def owner_of(self, prefix: str) -> str:
        entry = self.get(prefix)
        return entry[1] if entry is not None else ""

    def all_prefixes(self) -> dict[str, str]:
        with self._lock:
            result = {prefix: owner for prefix, (_router, owner) in self._official.items()}
            for plugin_id, (_router, owner) in self._ext.items():
                result[f"{EXT_SLOT_PREFIX}/{plugin_id}"] = owner
        return result

    # ---------------------------------------------------------- 回收
    def unbind_owner(self, owner: str) -> None:
        """撤掉该 owner 的全部官方槽与第三方槽（禁用/卸载/热重载时调用）。"""
        who = str(owner or "")
        if not who:
            return
        with self._lock:
            for prefix in [key for key, (_r, bound) in self._official.items() if bound == who]:
                self._official.pop(prefix, None)
            for plugin_id in [key for key, (_r, bound) in self._ext.items() if bound == who]:
                self._ext.pop(plugin_id, None)

    def clear(self) -> None:
        with self._lock:
            self._official.clear()
            self._ext.clear()


def _safe_plugin_state(runtime: Any, plugin_id: str) -> str:
    """查询插件运行态；不存在/查询失败一律当空串（后续按 6025 兜底）。"""
    if not plugin_id:
        return ""
    getter = getattr(runtime, "plugin_state", None)
    if callable(getter):
        try:
            state = str(getter(plugin_id) or "")
            if state:
                return state
        except Exception:  # noqa: BLE001 - 运行态查询失败不能把槽位请求打成 500
            pass
    # 有些最小 runtime 只实现 get_plugin，返回项里带 status/state 字段。
    info = _safe_get_plugin(runtime, plugin_id)
    if isinstance(info, dict):
        state = str(info.get("status") or info.get("state") or "")
        if state:
            return state
    # 兼容只实现 is_active 的最小 runtime。
    getter = getattr(runtime, "is_active", None)
    if callable(getter):
        try:
            return "active" if getter(plugin_id) else ""
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _safe_get_plugin(runtime: Any, plugin_id: str) -> dict | None:
    getter = getattr(runtime, "get_plugin", None)
    if not callable(getter):
        return None
    try:
        info = getter(plugin_id)
    except Exception:  # noqa: BLE001 - 插件不存在时 get_plugin 可能抛 6026
        return None
    return info if isinstance(info, dict) else None


def _is_locked(info: Any) -> bool:
    """运行态 `error.locked=True` 表示超时锁死，后续请求直接回 6029 不再重试。"""
    if not isinstance(info, dict):
        return False
    error = info.get("error")
    if isinstance(error, dict) and bool(error.get("locked")):
        return True
    return bool(info.get("locked"))


def _extract_result_info(result: Any) -> tuple[str, dict | None]:
    """从 ensure_active 返回值里尽力提取 `(status, info)`，兼容最小 fake runtime。"""
    if not isinstance(result, dict):
        return "", None
    nested = result.get("plugin") if isinstance(result.get("plugin"), dict) else result
    status = str(nested.get("status") or nested.get("state") or "")
    return status, nested


class SlotPrefixRoute(BaseRoute):
    """绑定一个前缀的槽位路由（官方槽或 `/api/ext` 第三方公共槽）。"""

    def __init__(
        self,
        prefix: str,
        slot_key: str,
        *,
        registry: RouteSlotRegistry,
        runtime: Any,
    ) -> None:
        self.prefix = _normalize_prefix(prefix)
        self.slot_key = str(slot_key or self.prefix)
        self.registry = registry
        self.runtime = runtime
        # 以下属性便于 Starlette/调试工具识别，不参与匹配逻辑。
        self.path = self.prefix
        self.name = f"slot:{self.slot_key}"

    def __repr__(self) -> str:
        return f"SlotPrefixRoute(prefix={self.prefix!r}, slot_key={self.slot_key!r})"

    # ---------------------------------------------------------- 匹配
    def matches(self, scope: dict) -> tuple[Match, dict]:
        """前缀边界匹配；精确等于前缀也返回 FULL，从根上杜绝 307。"""
        if scope.get("type") != "http":
            return Match.NONE, {}
        path = str(scope.get("path") or "")
        if path == self.prefix or path.startswith(self.prefix + "/"):
            return Match.FULL, {}
        return Match.NONE, {}

    async def handle(self, scope: dict, receive: Any, send: Any) -> None:
        await self.dispatch(scope, receive, send)

    # ---------------------------------------------------------- 分发
    async def dispatch(self, scope: dict, receive: Any, send: Any) -> None:
        if self.slot_key == EXT_SLOT_KEY or self.prefix == EXT_SLOT_PREFIX:
            await self._dispatch_ext(scope, receive, send)
            return
        await self._dispatch_official(scope, receive, send)

    async def _dispatch_official(self, scope: dict, receive: Any, send: Any) -> None:
        prefix = self.prefix
        router = self.registry.get_official(prefix)
        owner = self.registry.official_owner(prefix) or self.slot_key
        # 官方插件若被替换成 on-demand 版本：首次请求其前缀时惰性激活（与 /api/ext 同口径）。
        state_now = _safe_plugin_state(self.runtime, owner)
        # activating 期间路由可能已由 register 提前绑定（ctx.register_router 立即写入注册表），
        # 此时第二个请求不能因为 router 非空就绕过激活锁直接进接口；必须等 register 完整结束。
        if state_now == "activating" or (router is None and state_now == "inactive"):
            try:
                result = await self._ensure_active(owner)
                self._assert_usable(owner, result)
            except AppError as exc:
                await self._send_error(scope, receive, send, exc.code, exc.message)
                return
            router = self.registry.get_official(prefix)
        if router is None:
            state = _safe_plugin_state(self.runtime, owner)
            if state == "incompatible":
                await self._send_error(
                    scope,
                    receive,
                    send,
                    CODE_PLUGIN_API_VERSION,
                    f"插件 {owner} 与当前宿主 apiVersion 不兼容，接口槽 {prefix} 暂不可用",
                )
                return
            await self._send_error(
                scope,
                receive,
                send,
                CODE_PLUGIN_NOT_ENABLED,
                f"插件 {owner} 未启用或未绑定接口槽 {prefix}",
            )
            return
        await self._dispatch_router(scope, receive, send, prefix, router)

    async def _dispatch_ext(self, scope: dict, receive: Any, send: Any) -> None:
        path = str(scope.get("path") or "")
        # 已知 self.prefix == "/api/ext"
        rest = path[len(EXT_SLOT_PREFIX) :] if path.startswith(EXT_SLOT_PREFIX) else ""
        if not rest.startswith("/") or rest == "/":
            await self._send_error(scope, receive, send, CODE_NOT_FOUND, "接口路径不存在")
            return
        tail = rest[1:]
        plugin_id, _sep, _remainder = tail.partition("/")
        if not plugin_id:
            await self._send_error(scope, receive, send, CODE_NOT_FOUND, "接口路径不存在")
            return
        prefix = f"{EXT_SLOT_PREFIX}/{plugin_id}"
        # 防 /api/ext//x 这类拼不出规范前缀的请求被错误截断。
        if not (path == prefix or path.startswith(prefix + "/")):
            await self._send_error(scope, receive, send, CODE_NOT_FOUND, "接口路径不存在")
            return

        # 槽位自身的状态错误直接回 envelope（HTTP 200），端点内部抛出的 AppError/
        # HTTPException 才沿调用栈冒泡给宿主 handler。
        try:
            result = await self._ensure_active(plugin_id)
            self._assert_usable(plugin_id, result)
        except AppError as exc:
            await self._send_error(scope, receive, send, exc.code, exc.message)
            return
        router = self.registry.get_ext(plugin_id)
        if router is None:
            # ensure_active 可能返回后才写入状态（例如被标 incompatible/locked），再确认一次。
            try:
                self._assert_usable(plugin_id, None)
            except AppError as exc:
                await self._send_error(scope, receive, send, exc.code, exc.message)
                return
            await self._send_error(
                scope,
                receive,
                send,
                CODE_PLUGIN_NOT_ENABLED,
                f"插件 {plugin_id} 未启用或未提供接口槽 {prefix}",
            )
            return
        await self._dispatch_router(scope, receive, send, prefix, router)

    async def _ensure_active(self, plugin_id: str) -> Any:
        """on-demand 惰性激活入口；同步 runtime 放线程池执行，避免阻塞事件循环。"""
        ensure = getattr(self.runtime, "ensure_active", None)
        if not callable(ensure):
            return None
        try:
            if inspect.iscoroutinefunction(ensure):
                result = await ensure(plugin_id)
            else:
                # register 预算可达 5 秒：放到工作线程里等锁/join，事件循环仍能响应 health 等请求
                result = await asyncio.to_thread(ensure, plugin_id)
        except AppError as exc:
            # URL 里写了个不存在的插件 id：按「未安装/未启用」统一回 6025。
            if exc.code == CODE_PLUGIN_NOT_FOUND:
                raise AppError(
                    CODE_PLUGIN_NOT_ENABLED,
                    f"插件 {plugin_id} 未安装或未启用",
                    field="plugin",
                ) from exc
            raise
        if inspect.isawaitable(result):
            result = await result
        return result

    def _assert_usable(self, plugin_id: str, result: Any) -> None:
        state = _safe_plugin_state(self.runtime, plugin_id)
        res_state, res_info = _extract_result_info(result)
        if state == "incompatible" or res_state == "incompatible":
            raise AppError(
                CODE_PLUGIN_API_VERSION,
                f"插件 {plugin_id} 与当前宿主 apiVersion 不兼容",
                field="apiVersion",
            )
        info = _safe_get_plugin(self.runtime, plugin_id)
        # 锁定态优先按 `error.locked=True` 判定：普通激活失败（locked=False）可由 reload 重试。
        if _is_locked(info) or _is_locked(res_info):
            raise AppError(
                CODE_PLUGIN_STATE,
                f"插件 {plugin_id} 激活失败已锁定，请先停用后再重试",
                field="plugin",
            )

    async def _dispatch_router(
        self,
        scope: dict,
        receive: Any,
        send: Any,
        prefix: str,
        router: Any,
    ) -> None:
        path = str(scope.get("path") or "")
        rel = path[len(prefix) :] if path.startswith(prefix) else path
        # 槽根写 "" 或 "/" 都允许命中：两个候选都试一遍。
        candidates = ["/", ""] if rel in ("", "/") else [rel]
        new_root = str(scope.get("root_path") or "") + prefix
        routes = list(getattr(router, "routes", []) or [])
        saw_partial = False
        for cand in candidates:
            # 构造 C：root_path 指向槽前缀，path 仍带完整前缀，让子路由正则只看相对部分。
            child_scope = dict(scope, root_path=new_root, path=new_root + cand)
            for rt in routes:
                match, matched_scope = rt.matches(child_scope)
                if match is Match.FULL:
                    if matched_scope:
                        child_scope.update(matched_scope)
                    child_scope["route"] = rt
                    await rt.handle(child_scope, receive, send)
                    return
                if match is Match.PARTIAL:
                    saw_partial = True
        if saw_partial:
            await self._send_error(scope, receive, send, CODE_BAD_REQUEST, "请求方法不支持")
            return
        await self._send_error(scope, receive, send, CODE_NOT_FOUND, "接口路径不存在")

    @staticmethod
    async def _send_error(scope: dict, receive: Any, send: Any, code: int, message: str) -> None:
        # 统一走共享 envelope 构造完整四字段，避免手拼半截 dict。
        response = JSONResponse(envelope(code, message, data=None), status_code=200)
        await response(scope, receive, send)


def _iter_prefixes(official_prefixes: Mapping[str, Iterable[str]] | Iterable[str] | None) -> list[str]:
    if official_prefixes is None:
        return list(ALL_OFFICIAL_PREFIXES)
    if isinstance(official_prefixes, Mapping):
        return [str(prefix) for prefixes in official_prefixes.values() for prefix in prefixes]
    return [str(prefix) for prefix in official_prefixes]


def mount_slot_routes(
    app: Any,
    *,
    registry: RouteSlotRegistry,
    runtime: Any,
    official_prefixes: Mapping[str, Iterable[str]] | Iterable[str] | None = None,
) -> None:
    """一次性把官方槽前缀 + `/api/ext` 加进 `app.router.routes`。

    运行期只改 `registry` 的内部映射，不再增删 app.routes。
    插入位置会自动落在根静态挂载（`StaticFiles` 挂 "/"）之前：Starlette 的 Mount("/")
    是兜底路由，如果排在槽位前面会把 `/api/*` 全吃掉；即使组合根先 create_shell_app
    （内部已挂静态）再调用本函数，也能得到正确顺序。
    """
    router = getattr(app, "router", None)
    routes = getattr(router, "routes", None)
    if routes is None:
        return
    existing = {
        getattr(route, "prefix", "")
        for route in routes
        if isinstance(route, SlotPrefixRoute)
    }
    new_routes: list[SlotPrefixRoute] = []
    for raw_prefix in _iter_prefixes(official_prefixes):
        prefix = _normalize_prefix(raw_prefix)
        if prefix in existing:
            continue
        new_routes.append(SlotPrefixRoute(prefix, prefix, registry=registry, runtime=runtime))
        existing.add(prefix)
    if EXT_SLOT_PREFIX not in existing:
        new_routes.append(
            SlotPrefixRoute(EXT_SLOT_PREFIX, EXT_SLOT_KEY, registry=registry, runtime=runtime)
        )
        existing.add(EXT_SLOT_PREFIX)
    if not new_routes:
        return

    insert_at = len(routes)
    for index, route in enumerate(routes):
        if isinstance(route, Mount) and str(getattr(route, "path", "") or "") in ("", "/"):
            insert_at = index
            break
    routes[insert_at:insert_at] = new_routes


__all__ = [
    "ALL_OFFICIAL_PREFIXES",
    "EXT_SLOT_KEY",
    "EXT_SLOT_PREFIX",
    "OFFICIAL_SLOT_PREFIXES",
    "RouteSlotRegistry",
    "SlotPrefixRoute",
    "mount_slot_routes",
]
