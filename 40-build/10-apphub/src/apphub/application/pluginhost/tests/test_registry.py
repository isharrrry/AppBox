"""OwnerRegistry 与路由/服务/生命周期记账测试（计划 §4.3/§4.4/§4.5，Task 1.2）。"""

from __future__ import annotations

import threading

import pytest

from apphub.application.pluginhost import model as M
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.registry import (
    OwnerRegistry,
    RouteRegistry,
    ServiceRegistry,
)
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.errors import (
    CODE_PLUGIN_CONFLICT,
    CODE_PLUGIN_IN_USE,
    AppError,
)


def make_owner_registry() -> tuple[OwnerRegistry, dict]:
    routes = RouteRegistry()
    services = ServiceRegistry()
    capabilities = CapabilityRegistry()
    slots = SlotRegistry()
    bus = EventBus()
    registry = OwnerRegistry(
        routes=routes,
        services=services,
        capabilities=capabilities,
        slots=slots,
        event_bus=bus,
    )
    return registry, {
        "routes": routes,
        "services": services,
        "capabilities": capabilities,
        "slots": slots,
        "event_bus": bus,
    }


# ---------------------------------------------------------------- RouteRegistry


def test_route_registry_bind_conflict_and_unbind():
    routes = RouteRegistry()
    router_a, router_b = object(), object()
    routes.bind("/api/apps", router_a, "apphub-apps")
    assert routes.get("/api/apps") == (router_a, "apphub-apps")
    assert routes.owner_of("/api/apps") == "apphub-apps"
    assert routes.owner_of("/api/missing") == ""
    assert routes.all_prefixes() == {"/api/apps": "apphub-apps"}

    with pytest.raises(AppError) as excinfo:
        routes.bind("/api/apps", router_b, "third-party")
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    assert routes.get("/api/apps") == (router_a, "apphub-apps")

    routes.unbind_owner("apphub-apps")
    assert routes.get("/api/apps") is None
    # 解绑后可重新绑定
    routes.bind("/api/apps", router_b, "third-party")
    assert routes.owner_of("/api/apps") == "third-party"


# ---------------------------------------------------------------- ServiceRegistry


def test_service_registry_validation_and_lookup():
    services = ServiceRegistry()
    entry = services.register("apphub.event-log", {"impl": 1}, "apphub-events", priority=10)
    assert entry.name == "apphub.event-log"
    assert entry.priority == 10
    assert services.has("apphub.event-log") is True
    assert services.get("apphub.event-log") == {"impl": 1}
    assert services.get("missing", "fallback") == "fallback"
    assert services.owners_of("apphub.event-log") == ["apphub-events"]

    with pytest.raises(AppError) as excinfo:
        services.register("apphub.event-log", {"impl": 2}, "apphub-events")
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT

    with pytest.raises(AppError) as excinfo:
        services.register("", object(), "p")
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT

    # priority 高者胜；同 priority 按 owner 字典序
    services.register("svc", "low", "z-owner", priority=1)
    services.register("svc", "high-b", "b-owner", priority=5)
    services.register("svc", "high-a", "a-owner", priority=5)
    assert services.resolve("svc").owner == "a-owner"
    assert services.get("svc") == "high-a"

    # 显式 preferred provider 优先于 priority
    # preferred 的 value 是「提供方插件 owner」，不是服务对象本身
    services.set_preferred({"svc": "z-owner"})
    assert services.preferred_map() == {"svc": "z-owner"}
    assert services.get("svc") == "low"
    # preferred 指向不存在的 owner 时回退到优先级解析
    services.set_preferred({"svc": "ghost"})
    assert services.get("svc") == "high-a"
    services.set_preferred(None)

    services.unregister_owner("a-owner")
    assert services.resolve("svc").owner == "b-owner"
    services.unregister_owner("b-owner")
    assert services.resolve("svc").owner == "z-owner"
    services.unregister_owner("z-owner")
    assert services.has("svc") is False


def test_owner_registry_sets_official_priority_and_third_party_zero():
    registry, parts = make_owner_registry()
    registry.register_service("test-third", "apphub.event-log", "third")
    registry.register_service("apphub-events", "apphub.event-log", "official")
    # 官方 10 > 第三方默认 0：即使第三方 id 字典序更靠前，也选官方
    assert parts["services"].resolve("apphub.event-log").owner == "apphub-events"
    assert parts["services"].get("apphub.event-log") == "official"
    # 第三方显式 priority 仍可被 preferred 覆盖；未被 preferred 时高 priority 生效
    registry.register_service("test-other", "svc-explicit", "x", priority=50)
    registry.register_service("apphub-resource", "svc-explicit", "official")
    assert parts["services"].resolve("svc-explicit").owner == "test-other"
    assert parts["services"].get("svc-explicit") == "x"


# ---------------------------------------------------------------- OwnerRegistry 注册与回收


def test_owner_registry_register_dispatches_and_capability_fqn():
    registry, parts = make_owner_registry()
    router = object()
    registry.register_router("p1", "/api/ext/p1", router)
    assert parts["routes"].get("/api/ext/p1") == (router, "p1")

    registry.register_service("p1", "svc", {"x": 1})
    assert parts["services"].get("svc") == {"x": 1}

    fqn = registry.register_capability("p1", {"object": "app", "action": "list", "title": "列表"}, lambda args: [])
    assert fqn == "apphub:p1:app.list"
    assert parts["capabilities"].get(fqn).owner == "p1"

    contribution = M.SlotContribution(slot="shell.topbar.status", mode="append")
    assert registry.apply_slot("p1", contribution) is True
    assert len(parts["slots"].entries_for("shell.topbar.status")) == 1


def test_owner_registry_subscriptions_follow_owner():
    registry, parts = make_owner_registry()
    got_p: list[dict] = []
    got_other: list[dict] = []
    registry.subscribe("p1", got_p.append)
    registry.subscribe("other", got_other.append)
    parts["event_bus"].publish(kind="t", text="one")
    assert len(got_p) == 1 and len(got_other) == 1
    parts["event_bus"].remove_owner("p1")
    parts["event_bus"].publish(kind="t", text="two")
    assert len(got_p) == 1
    assert len(got_other) == 2


def test_owner_registry_phase_callbacks_validation_and_order():
    registry, _ = make_owner_registry()
    with pytest.raises(AppError) as excinfo:
        registry.on_phase("p1", "unknown", lambda: None)
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    with pytest.raises(AppError) as excinfo:
        registry.on_phase("p1", "recover", "not-callable")
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT
    with pytest.raises(AppError) as excinfo:
        registry.on_dispose("p1", None)
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT

    calls: list[str] = []
    registry.on_phase("p-b", "recover", lambda: calls.append("b"), order=1)
    registry.on_phase("p-a", "recover", lambda: calls.append("a"), order=1)
    registry.on_phase("p-c", "recover", lambda: calls.append("c"), order=0)
    registry.on_phase("p-a", "daemon", lambda: calls.append("daemon"))

    recover = registry.phase_callbacks("recover")
    assert [item.owner for item in recover] == ["p-c", "p-a", "p-b"]
    assert [item.phase for item in registry.phase_callbacks("daemon")] == ["daemon"]
    assert registry.phase_callbacks("reconcile") == []
    for item in recover:
        item.callback()
    assert calls == ["c", "a", "b"]


def test_owner_registry_spawn_thread_tracked():
    registry, _ = make_owner_registry()
    done = threading.Event()
    thread = registry.spawn_thread("p1", lambda: done.set(), name="test-plugin-thread")
    assert done.wait(2.0)
    assert thread.name == "test-plugin-thread"
    assert thread.daemon is True
    assert registry.thread_count("p1") == 1
    assert registry.thread_count("other") == 0
    with pytest.raises(AppError) as excinfo:
        registry.spawn_thread("p1", None)
    assert excinfo.value.code == CODE_PLUGIN_CONFLICT


def test_owner_registry_leases_and_assert_not_in_use():
    registry, _ = make_owner_registry()
    lease_id = registry.acquire_lease("p1", "正在处理请求")
    assert registry.active_leases("p1") == [{"lease_id": lease_id, "reason": "正在处理请求"}]

    with pytest.raises(AppError) as excinfo:
        registry.assert_not_in_use("p1")
    assert excinfo.value.code == CODE_PLUGIN_IN_USE
    assert "活跃租约" in excinfo.value.message

    with pytest.raises(AppError) as excinfo:
        registry.assert_not_in_use("p1", dependents=["dep-a", "dep-b"])
    assert excinfo.value.code == CODE_PLUGIN_IN_USE
    assert "dep-a" in excinfo.value.message

    assert registry.release_lease("p1", "no-such-lease") is False
    assert registry.release_lease("p1", lease_id) is True
    registry.assert_not_in_use("p1")  # 无租约不抛


def test_dispose_owner_runs_callbacks_reverse_and_clears_everything():
    registry, parts = make_owner_registry()
    events: list[str] = []

    registry.register_router("p1", "/api/ext/p1", object())
    registry.register_service("p1", "svc", object())
    registry.register_capability(
        "p1", {"object": "app", "action": "list"}, lambda args: []
    )
    registry.apply_slot(
        "p1", M.SlotContribution(slot="shell.topbar.status", mode="append")
    )
    sub_events: list[dict] = []
    registry.subscribe("p1", sub_events.append)
    registry.on_phase("p1", "recover", lambda: None)
    registry.acquire_lease("p1", "busy")
    done = threading.Event()
    registry.spawn_thread("p1", lambda: done.set())
    assert done.wait(2.0)

    registry.on_dispose("p1", lambda: events.append("a"))
    registry.on_dispose("p1", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    registry.on_dispose("p1", lambda: events.append("c"))

    warnings = registry.dispose_owner("p1", plugin_dispose=lambda: events.append("plugin"))

    assert events == ["plugin", "c", "a"]
    assert any("on_dispose 回调异常" in item for item in warnings)
    assert parts["routes"].get("/api/ext/p1") is None
    assert parts["services"].has("svc") is False
    assert parts["capabilities"].get("apphub:p1:app.list") is None
    assert parts["slots"].entries_for("shell.topbar.status") == []
    assert registry.phase_callbacks("recover") == []
    assert registry.active_leases("p1") == []
    assert registry.thread_count("p1") == 0

    parts["event_bus"].publish(kind="t", text="after-dispose")
    assert sub_events == []


def test_dispose_owner_with_plugin_dispose_exception_still_cleans():
    registry, parts = make_owner_registry()
    registry.register_router("p2", "/api/ext/p2", object())

    def bad_dispose():
        raise ValueError("dispose failed")

    warnings = registry.dispose_owner("p2", plugin_dispose=bad_dispose)
    assert any("dispose 回调异常" in item for item in warnings)
    assert parts["routes"].get("/api/ext/p2") is None
