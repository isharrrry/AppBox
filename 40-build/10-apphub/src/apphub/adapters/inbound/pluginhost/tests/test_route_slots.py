"""路由槽分发测试（计划 Task 1.4 / §4.6）。

覆盖：
- 前缀精确匹配无 307（无尾斜杠 `/api/services` 直接回 HTTP 200 envelope）；
- 官方槽 `""` 与 `"/"` 两种根写法都能命中，`{param}` 与中文 query 构造 C 正确；
- 方法不匹配 6010、未知子路径 6001（完整四字段 envelope）；
- `/api/services-ext` 不被 `/api/services` 槽拦截；
- `/api/ext/<pluginId>` 惰性激活、incompatible 6028、locked 6029、无 router 6025；
- 端点抛 AppError 与未捕获异常分别映射为 HTTP 200 envelope 与 HTTP 500 + 6999。
"""

from __future__ import annotations

import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from apphub.adapters.inbound.pluginhost.route_slots import (
    ALL_OFFICIAL_PREFIXES,
    OFFICIAL_SLOT_PREFIXES,
    RouteSlotRegistry,
    mount_slot_routes,
)
from apphub.adapters.inbound.shell_http import create_shell_app
from apphub.application.shared.envelope import envelope
from apphub.application.shared.errors import (
    CODE_BAD_REQUEST,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_PLUGIN_API_VERSION,
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_NOT_ENABLED,
    CODE_PLUGIN_NOT_FOUND,
    CODE_PLUGIN_STATE,
    AppError,
)

ENVELOPE_KEYS = {"code", "message", "data", "trace_id"}


class FakeRuntime:
    """最小 fake runtime：只提供槽位分发会调用的方法与可配置状态。"""

    def __init__(self, states=None, infos=None, raise_on_ensure=None, on_ensure=None):
        self.states = dict(states or {})
        self.infos = dict(infos or {})
        self.ensure_calls: list[str] = []
        self.raise_on_ensure = dict(raise_on_ensure or {})
        self.on_ensure = on_ensure

    def plugin_state(self, plugin_id: str) -> str:
        return self.states.get(plugin_id, "")

    def get_plugin(self, plugin_id: str) -> dict:
        if plugin_id in self.infos:
            return self.infos[plugin_id]
        raise AppError(CODE_PLUGIN_NOT_FOUND, f"插件不存在：{plugin_id}", field="plugin_id")

    def ensure_active(self, plugin_id: str) -> dict:
        self.ensure_calls.append(plugin_id)
        if plugin_id in self.raise_on_ensure:
            raise self.raise_on_ensure[plugin_id]
        if callable(self.on_ensure):
            self.on_ensure(plugin_id)
        return {"status": self.states.get(plugin_id, "")}


class NoAuthSettings:
    enabled = False

    def verify(self, token: str) -> bool:  # pragma: no cover - 未启用令牌不会走到
        return True


def make_app(runtime: FakeRuntime, registry: RouteSlotRegistry):
    app = create_shell_app(console_settings=NoAuthSettings(), runtime=runtime)
    mount_slot_routes(app, registry=registry, runtime=runtime)
    return app


def root_router(path: str, marker: str) -> APIRouter:
    """构造一个只有根路由的 APIRouter；path 可为 "" 或 "/" 两种写法。"""
    router = APIRouter()

    @router.get(path)
    def _root(request: Request):
        return envelope(
            data={
                "marker": marker,
                "path": request.url.path,
                "root_path": request.scope.get("root_path", ""),
            }
        )

    return router


def test_official_prefix_table_matches_contract():
    assert OFFICIAL_SLOT_PREFIXES["apphub-services"] == (
        "/api/services",
        "/api/ports",
        "/api/groups",
        "/api/tick",
        "/api/config",
        "/api/admin/services",
        "/api/legends",
    )
    assert OFFICIAL_SLOT_PREFIXES["apphub-resource"] == ("/api/resource",)
    assert OFFICIAL_SLOT_PREFIXES["apphub-notes"] == ("/api/notes",)
    assert OFFICIAL_SLOT_PREFIXES["apphub-apps"] == (
        "/api/apps",
        "/api/repositories",
        "/api/transfers",
        "/api/publishing",
    )
    assert set(ALL_OFFICIAL_PREFIXES) == {
        prefix for prefixes in OFFICIAL_SLOT_PREFIXES.values() for prefix in prefixes
    }


def test_unbound_official_slot_returns_6025_without_redirect():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    client = TestClient(app, follow_redirects=False)

    for url in ("/api/services", "/api/services/"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        body = resp.json()
        assert set(body) == ENVELOPE_KEYS
        assert body["code"] == CODE_PLUGIN_NOT_ENABLED
        assert body["data"] is None


def test_unbound_official_slot_owner_incompatible_returns_6028():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime(states={"apphub-services": "incompatible"})
    client = TestClient(make_app(runtime, registry), follow_redirects=False)

    resp = client.get("/api/services")
    assert resp.status_code == 200
    assert resp.json()["code"] == CODE_PLUGIN_API_VERSION


def test_bind_rules_and_unbind_owner():
    registry = RouteSlotRegistry()
    router = root_router("/", "x")

    with pytest.raises(AppError) as wrong_owner:
        registry.bind_official("/api/services", router, "apphub-notes")
    assert wrong_owner.value.code == CODE_PLUGIN_CONFLICT

    with pytest.raises(AppError) as not_official:
        registry.bind_official("/api/unknown", router, "apphub-services")
    assert not_official.value.code == CODE_PLUGIN_CONFLICT

    # RouteRegistry 兼容入口：/api/ext/<id> 自动进第三方表
    registry.bind("/api/ext/p1", router, "p1")
    assert registry.get_ext("p1") is router
    assert registry.all_prefixes()["/api/ext/p1"] == "p1"
    registry.unbind_owner("p1")
    assert registry.get_ext("p1") is None


@pytest.mark.parametrize("root_path", ["", "/"])
def test_bound_root_router_hits_with_and_without_trailing_slash(root_path):
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    registry.bind_official("/api/services", root_router(root_path, f"root{root_path or 'empty'}"), "apphub-services")
    client = TestClient(app, follow_redirects=False)

    # 根路由写 "" 或 "/"，无尾斜杠与有尾斜杠两个 URL 都要能命中，且都不得 307。
    for url in ("/api/services", "/api/services/"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        body = resp.json()
        assert body["code"] == 0
        assert body["data"]["marker"] == f"root{root_path or 'empty'}"

    # 同一 prefix 重复绑定（即使同一 owner）按契约回 6030；reload 需先 unbind_owner。
    with pytest.raises(AppError) as duplicate:
        registry.bind_official("/api/services", root_router("/", "dup"), "apphub-services")
    assert duplicate.value.code == CODE_PLUGIN_CONFLICT
    registry.unbind_owner("apphub-services")
    registry.bind_official("/api/services", root_router("/", "rebound"), "apphub-services")
    assert client.get("/api/services").json()["data"]["marker"] == "rebound"


def test_param_and_chinese_query_use_construction_c():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    router = APIRouter()

    @router.get("/items/{item_id}")
    def get_item(item_id: str, q: str = "", request: Request = None):
        return envelope(
            data={
                "item_id": item_id,
                "q": q,
                "path": request.url.path,
                "root_path": request.scope.get("root_path", ""),
            }
        )

    registry.bind_official("/api/services", router, "apphub-services")
    client = TestClient(app, follow_redirects=False)

    resp = client.get("/api/services/items/42", params={"q": "中文 空格+加号"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["item_id"] == "42"
    assert data["q"] == "中文 空格+加号"
    # 构造 C 让子路由看到完整 URL，同时 root_path 指向槽前缀、子路由正则只看相对部分。
    assert data["path"] == "/api/services/items/42"
    assert data["root_path"] == "/api/services"


def test_method_mismatch_and_unknown_subpath_return_full_envelopes():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    router = APIRouter()

    @router.get("/ping")
    def ping():
        return envelope(data={"pong": True})

    registry.bind_official("/api/services", router, "apphub-services")
    client = TestClient(app, follow_redirects=False)

    mismatch = client.post("/api/services/ping")
    assert mismatch.status_code == 200
    body = mismatch.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == CODE_BAD_REQUEST
    assert body["message"] == "请求方法不支持"
    assert body["data"] is None

    missing = client.get("/api/services/does-not-exist")
    assert missing.status_code == 200
    body = missing.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == CODE_NOT_FOUND
    assert body["message"] == "接口路径不存在"
    assert body["data"] is None


def test_slot_prefix_boundary_does_not_intercept_similarly_named_path():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    registry.bind_official("/api/services", root_router("/", "slot"), "apphub-services")

    # 直接挂一个同前缀但非边界的业务路由，验证槽位没把它吃掉。
    @app.get("/api/services-ext")
    def services_ext():
        return envelope(data={"direct": True})

    client = TestClient(app, follow_redirects=False)
    resp = client.get("/api/services-ext")
    assert resp.status_code == 200
    assert resp.json()["data"] == {"direct": True}


def test_ext_slot_lazily_activates_plugin_and_dispatches():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime(states={"p1": "inactive"})
    app = make_app(runtime, registry)
    client = TestClient(app, follow_redirects=False)

    ext_router = APIRouter()

    @ext_router.get("/hello")
    def hello(q: str = ""):
        return envelope(data={"plugin": "p1", "q": q})

    @ext_router.get("/")
    def ext_root():
        return envelope(data={"plugin": "p1", "root": True})

    def activate(plugin_id: str) -> None:
        # 真实 runtime 的 ensure_active 对已激活插件是幂等的，不会重复 register/router 绑定。
        if plugin_id == "p1" and registry.get_ext(plugin_id) is None:
            runtime.states["p1"] = "active"
            registry.bind_ext("p1", ext_router, "p1")

    runtime.on_ensure = activate

    resp = client.get("/api/ext/p1/hello", params={"q": "你好"})
    assert resp.status_code == 200
    assert resp.json()["code"] == 0
    assert resp.json()["data"] == {"plugin": "p1", "q": "你好"}
    assert runtime.ensure_calls == ["p1"]

    # 精确 `/api/ext/p1` 也直接 FULL 命中，不 307。
    root_resp = client.get("/api/ext/p1")
    assert root_resp.status_code == 200
    assert root_resp.json()["data"] == {"plugin": "p1", "root": True}
    assert runtime.ensure_calls == ["p1", "p1"]


def test_ext_slot_errors_cover_disabled_incompatible_locked_and_not_found():
    registry = RouteSlotRegistry()

    # 1) 未启用 / 没有绑定 router -> 6025
    runtime_disabled = FakeRuntime(states={"p2": "disabled"})
    client = TestClient(make_app(runtime_disabled, registry), follow_redirects=False)
    resp = client.get("/api/ext/p2/hello")
    assert resp.status_code == 200
    assert resp.json()["code"] == CODE_PLUGIN_NOT_ENABLED
    assert runtime_disabled.ensure_calls == ["p2"]

    # 2) 运行态 incompatible -> 6028
    runtime_incompat = FakeRuntime(states={"p3": "incompatible"})
    client = TestClient(make_app(runtime_incompat, registry), follow_redirects=False)
    resp = client.get("/api/ext/p3/hello")
    assert resp.status_code == 200
    assert resp.json()["code"] == CODE_PLUGIN_API_VERSION

    # 3) error + locked=True -> 6029
    runtime_locked = FakeRuntime(
        states={"p4": "error"},
        infos={
            "p4": {
                "id": "p4",
                "status": "error",
                "error": {"code": 6032, "message": "超时", "phase": "register", "locked": True},
            }
        },
    )
    client = TestClient(make_app(runtime_locked, registry), follow_redirects=False)
    resp = client.get("/api/ext/p4/hello")
    assert resp.status_code == 200
    assert resp.json()["code"] == CODE_PLUGIN_STATE

    # 4) ensure_active 直接抛 6029 也原样透出
    runtime_raise = FakeRuntime(
        states={"p5": "error"},
        raise_on_ensure={"p5": AppError(CODE_PLUGIN_STATE, "已锁定", field="plugin")},
    )
    client = TestClient(make_app(runtime_raise, registry), follow_redirects=False)
    assert client.get("/api/ext/p5/hello").json()["code"] == CODE_PLUGIN_STATE

    # 5) 插件不存在（runtime 抛 6026）按「未安装/未启用」统一回 6025
    runtime_missing = FakeRuntime(
        raise_on_ensure={"nope": AppError(CODE_PLUGIN_NOT_FOUND, "不存在")},
    )
    client = TestClient(make_app(runtime_missing, registry), follow_redirects=False)
    assert client.get("/api/ext/nope/hello").json()["code"] == CODE_PLUGIN_NOT_ENABLED


def test_app_error_and_unhandled_exception_mapping():
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    app = make_app(runtime, registry)
    router = APIRouter()

    @router.get("/app-error")
    def app_error():
        raise AppError(CODE_PLUGIN_API_VERSION, "版本不符", field="apiVersion")

    @router.get("/boom")
    def boom():
        raise RuntimeError("boom")

    registry.bind_official("/api/services", router, "apphub-services")

    client = TestClient(app, follow_redirects=False)
    resp = client.get("/api/services/app-error")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == CODE_PLUGIN_API_VERSION
    assert body["message"] == "版本不符"

    # 未捕获异常走 ServerErrorMiddleware -> 500 + 6999；TestClient 要关掉 re-raise 才能读响应。
    raw_client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    crashed = raw_client.get("/api/services/boom")
    assert crashed.status_code == 500
    body = crashed.json()
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == CODE_INTERNAL


def test_mount_slot_routes_is_idempotent_and_precedes_root_static_mount(tmp_path):
    registry = RouteSlotRegistry()
    runtime = FakeRuntime()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")

    app = create_shell_app(console_settings=NoAuthSettings(), runtime=runtime, web_dist=dist)
    # 即使壳内部已经挂了根 StaticFiles，后调 mount_slot_routes 也会插到 Mount 之前。
    mount_slot_routes(app, registry=registry, runtime=runtime)
    mount_slot_routes(app, registry=registry, runtime=runtime)

    slot_routes = [r for r in app.router.routes if getattr(r, "prefix", "") in ALL_OFFICIAL_PREFIXES]
    assert len(slot_routes) == len(ALL_OFFICIAL_PREFIXES)
    ext_routes = [r for r in app.router.routes if getattr(r, "prefix", "") == "/api/ext"]
    assert len(ext_routes) == 1

    mount_index = next(i for i, r in enumerate(app.router.routes) if type(r).__name__ == "Mount")
    assert all(
        app.router.routes.index(route) < mount_index
        for route in (*slot_routes, *ext_routes)
    )
    # SPA 首页仍可用，API 也仍可用
    client = TestClient(app, follow_redirects=False)
    assert client.get("/index.html").status_code == 200
    assert client.get("/api/services").json()["code"] == CODE_PLUGIN_NOT_ENABLED
