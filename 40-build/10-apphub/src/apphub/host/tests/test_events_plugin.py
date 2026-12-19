"""apphub-events 插件后端集成测试（P3 Task 3.1）。

用真实内核对象组装最小宿主（OwnerRegistry + SettingsHub + 最小 host），
经 ModuleLoader 加载插件入口并调 `register(ctx)`，验证 EventLogProvider 语义、
EventBus 桥接、持久化、清空与释放/失效边界。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.manifest import parse_manifest
from apphub.application.pluginhost.registry import OwnerRegistry, RouteRegistry, ServiceRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.errors import CODE_PLUGIN_STATE, AppError
from apphub.plugin_sdk.ports import SERVICE_EVENT_LOG, EventLogProvider

APP_ROOT = Path(__file__).resolve().parents[4]
PLUGIN_DIR = APP_ROOT / "plugins" / "apphub-events"
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
PYTHON_ENTRY = "py/apphub_events_lib/plugin.py"
PLUGIN_ID = "apphub-events"


class _MinimalHost:
    """PluginContext 需要的最小宿主面（契约 §4.5）。"""

    def __init__(self, tmp_path: Path) -> None:
        self.host_paths = {
            "config_dir": str(tmp_path / "config"),
            "data_root": str(tmp_path / "data"),
            "repo_root": str(tmp_path),
            "plugins_dir": str(tmp_path / "plugins"),
        }
        self.settings_hub = SettingsHub(
            tmp_path / "plugin-data", Credentials(tmp_path / "credentials.json")
        )
        self.platform_facade = None
        self.routes = RouteRegistry()
        self.services = ServiceRegistry()
        self.capabilities = CapabilityRegistry()
        self.slots = SlotRegistry()
        self.event_bus = EventBus(
            provider_resolver=lambda: self.services.get(SERVICE_EVENT_LOG)
        )
        self.registry = OwnerRegistry(
            routes=self.routes,
            services=self.services,
            capabilities=self.capabilities,
            slots=self.slots,
            event_bus=self.event_bus,
        )

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return ()


def _manifest_raw() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path: Path):
    raw = _manifest_raw()
    tab = raw["contributes"]["settingsTabs"][0]
    host = _MinimalHost(tmp_path)
    host.settings_hub.register_schema(PLUGIN_ID, tab["schema"])

    loader = ModuleLoader()
    module = loader.load(PLUGIN_ID, PLUGIN_DIR, PYTHON_ENTRY)
    activation = PluginActivation(PLUGIN_ID)
    ctx = PluginContext(plugin_id=PLUGIN_ID, activation=activation, host=host)
    activation.ctx = ctx
    dispose = module.register(ctx)
    activation.dispose = dispose
    assert callable(dispose)

    bundle = SimpleNamespace(
        host=host,
        loader=loader,
        module=module,
        activation=activation,
        ctx=ctx,
        dispose=dispose,
        services=host.services,
        routes=host.routes,
        event_bus=host.event_bus,
        settings_hub=host.settings_hub,
        provider=host.services.get(SERVICE_EVENT_LOG),
    )
    try:
        yield bundle
    finally:
        host.registry.dispose_owner(PLUGIN_ID, plugin_dispose=dispose)
        loader.unload_all()


def _settings(env, **overrides) -> dict:
    """构造一个返回固定设置的 getter（用于独立 provider 的持久化测试）。"""
    values = {
        "max_events": 300,
        "persist": False,
        "retention_days": 7,
        "auto_refresh": False,
        "refresh_interval_s": 3,
        **overrides,
    }
    return lambda: dict(values)


def _event(seq: int, at: float, **overrides) -> dict:
    base = {
        "seq": seq,
        "at": at,
        "service_id": "demo-web",
        "kind": "start",
        "text": f"事件 {seq}",
        "source": "supervisor",
        "plugin_id": "apphub-services",
        "level": "info",
        "data": {"seq": seq},
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- manifest
def test_manifest_is_valid_and_declares_expected_contributions():
    raw = _manifest_raw()
    manifest = parse_manifest(raw, dir_name=f"{PLUGIN_ID}@1.0.0")

    assert manifest.schema == 1
    assert manifest.id == PLUGIN_ID
    assert manifest.name == "事件日志"
    assert manifest.version == "1.0.0"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == ()
    assert manifest.entries == {"python": PYTHON_ENTRY, "web": "web/index.mjs"}

    assert [(item.path, item.label, item.icon, item.order) for item in manifest.nav] == [
        ("/events", "事件", "clock", 30.0)
    ]
    assert len(manifest.routes) == 1
    route = manifest.routes[0]
    assert (route.path, route.title, route.mode, route.component_export, route.keep_alive) == (
        "/events",
        "事件",
        "component",
        "default",
        True,
    )
    assert route.keywords == ("日志", "事件流")

    assert len(manifest.settings_tabs) == 1
    tab = manifest.settings_tabs[0]
    assert (tab.id, tab.title, tab.icon, tab.order, tab.mode, tab.component_export) == (
        PLUGIN_ID,
        "事件日志",
        "clock",
        30.0,
        "component",
        "Settings",
    )
    fields = tab.schema["fields"]
    assert set(fields) == {
        "max_events",
        "persist",
        "retention_days",
        "auto_refresh",
        "refresh_interval_s",
    }
    assert fields["max_events"]["default"] == 300
    assert (fields["max_events"]["min"], fields["max_events"]["max"]) == (100, 5000)
    assert fields["persist"]["default"] is False
    assert (fields["retention_days"]["min"], fields["retention_days"]["max"]) == (1, 90)
    assert fields["auto_refresh"]["default"] is False
    assert (fields["refresh_interval_s"]["min"], fields["refresh_interval_s"]["max"]) == (2, 60)

    assert "slots" not in manifest.contributes
    assert "capabilities" not in manifest.contributes
    assert (PLUGIN_DIR / PYTHON_ENTRY).is_file()


# ---------------------------------------------------------------- 注册与路由
def test_register_exposes_service_and_clear_router(env):
    provider = env.services.get(SERVICE_EVENT_LOG)
    assert provider is not None
    assert isinstance(provider, EventLogProvider)

    bound = env.routes.get("/api/ext/apphub-events")
    assert bound is not None
    router, owner = bound
    assert owner == PLUGIN_ID
    routes = {(route.path, tuple(sorted(route.methods or ()))) for route in router.routes}
    assert ("/clear", ("GET",)) in routes
    assert ("/clear", ("POST",)) in routes


# ---------------------------------------------------------------- 内存缓冲与筛选
def test_ingest_query_filters_limit_and_desc_order(env):
    provider = env.provider
    now = time.time()
    provider.ingest(
        _event(1, now + 1, service_id="demo-web", source="supervisor", kind="start", text="示例服务启动", level="info")
    )
    provider.ingest(
        _event(2, now + 2, service_id="worker", source="watchdog", kind="error", text="API process failed", level="error")
    )
    provider.ingest(
        _event(3, now + 3, service_id="worker", source="supervisor", kind="ready", text="后端已就绪", level="info")
    )
    provider.ingest(
        _event(4, now + 4, service_id="demo-console", source="watchdog", kind="watchdog", text="Watchdog 巡检", level="warning")
    )

    all_items = provider.query(limit=80)
    assert [item["seq"] for item in all_items] == [4, 3, 2, 1]
    for item in all_items:
        assert {"seq", "at", "service_id", "kind", "text", "source", "plugin_id", "level", "data"} <= set(item)
        assert {"service_id", "kind", "text", "at"} <= set(item)

    assert [item["seq"] for item in provider.query(service_id="worker")] == [3, 2]
    assert [item["seq"] for item in provider.query(source="watchdog")] == [4, 2]
    assert [item["seq"] for item in provider.query(kind="start")] == [1]
    assert [item["seq"] for item in provider.query(level="info")] == [3, 1]
    assert [item["seq"] for item in provider.query(level="error")] == [2]
    # q 大小写不敏感，且覆盖 text/source/kind/service_id 四个字段
    assert [item["seq"] for item in provider.query(q="api")] == [2]
    assert [item["seq"] for item in provider.query(q="WATCHDOG")] == [4, 2]
    assert [item["seq"] for item in provider.query(q="demo-console")] == [4]
    assert [item["seq"] for item in provider.query(q="就绪")] == [3]
    assert [item["seq"] for item in provider.query(q="不存在的词")] == []

    assert [item["seq"] for item in provider.query(limit=2)] == [4, 3]
    assert [item["seq"] for item in provider.query(service_id="worker", limit=1)] == [3]


def test_max_events_is_read_dynamically_from_settings(env):
    env.settings_hub.save(PLUGIN_ID, {"max_events": 100})
    provider = env.provider
    base = time.time()
    for seq in range(1, 151):
        provider.ingest(_event(seq, base + seq))

    rows = provider.query(limit=500)
    assert len(rows) == 100
    assert rows[0]["seq"] == 150
    assert rows[-1]["seq"] == 51


def test_duplicate_seq_is_ignored(env):
    provider = env.provider
    first = _event(7, time.time(), text="第一次")
    replay = _event(7, time.time(), text="重放应被忽略")
    provider.ingest(first)
    provider.ingest(first)
    provider.ingest(replay)
    rows = provider.query()
    assert len(rows) == 1
    assert rows[0]["text"] == "第一次"


def test_query_returns_copies_not_internal_state(env):
    provider = env.provider
    provider.ingest(_event(1, time.time(), data={"nested": "旧值"}))
    rows = provider.query()
    rows[0]["text"] = "被调用方改掉"
    rows[0]["data"]["nested"] = "被调用方改掉"
    again = provider.query()
    assert again[0]["text"] == "事件 1"
    assert again[0]["data"] == {"nested": "旧值"}


# ---------------------------------------------------------------- 清空
def test_clear_returns_count_and_empties_buffer(env):
    provider = env.provider
    base = time.time()
    for seq in (1, 2, 3):
        provider.ingest(_event(seq, base + seq))
    assert len(provider.query()) == 3

    assert provider.clear() == 3
    assert provider.query() == []
    assert provider.clear() == 0


def test_clear_router_get_and_post_return_cleared_count(env):
    provider = env.provider
    router, _owner = env.routes.get("/api/ext/apphub-events")
    endpoints = {tuple(route.methods)[0]: route.endpoint for route in router.routes if route.path == "/clear"}

    provider.ingest(_event(1, time.time()))
    payload = endpoints["GET"]()
    assert payload["code"] == 0
    assert payload["data"] == {"cleared": 1}

    provider.ingest(_event(2, time.time()))
    provider.ingest(_event(3, time.time()))
    payload = endpoints["POST"]()
    assert payload["data"] == {"cleared": 2}
    assert provider.query() == []


# ---------------------------------------------------------------- 持久化
def test_persist_survives_reopen_and_clear(tmp_path: Path, env):
    Provider = env.module.RingEventLog
    data_dir = tmp_path / "events-data"
    getter = _settings(env, persist=True, max_events=300)

    first = Provider(data_dir=data_dir, settings_getter=getter)
    now = time.time()
    first.ingest(_event(1, now + 1, text="第一条"))
    first.ingest(_event(2, now + 2, text="第二条"))
    first.ingest(_event(3, now + 3, text="第三条"))
    assert first.query() and [item["seq"] for item in first.query()] == [3, 2, 1]
    assert (data_dir / "events.sqlite3").is_file()
    first.close()

    reopened = Provider(data_dir=data_dir, settings_getter=getter)
    rows = reopened.query()
    assert [item["seq"] for item in rows] == [3, 2, 1]
    assert rows[0]["text"] == "第三条"
    # 重启后重复 seq 重放仍被忽略
    reopened.ingest(_event(3, now + 99, text="重放"))
    assert len(reopened.query()) == 3
    # 持久化模式下按过滤条件从库读取
    assert [item["seq"] for item in reopened.query(service_id="demo-web", limit=2)] == [3, 2]
    assert [item["seq"] for item in reopened.query(q="第二条")] == [2]

    assert reopened.clear() == 3
    assert reopened.query() == []
    reopened.close()

    third = Provider(data_dir=data_dir, settings_getter=getter)
    assert third.query() == []
    third.close()


def test_persist_retention_days_cleans_expired_rows(tmp_path: Path, env):
    Provider = env.module.RingEventLog
    data_dir = tmp_path / "retention"
    getter = _settings(env, persist=True, retention_days=1)
    provider = Provider(data_dir=data_dir, settings_getter=getter)
    now = time.time()
    provider.ingest(_event(1, now - 3 * 86400, text="三天前"))
    provider.ingest(_event(2, now, text="刚刚"))

    rows = provider.query()
    # 过期记录在 query 时顺带清理
    assert [item["seq"] for item in rows] == [2]
    assert provider.query(q="三天前") == []
    provider.close()


# ---------------------------------------------------------------- EventBus 桥与 ctx
def test_event_bus_publish_reaches_provider_with_all_fields(env):
    published = env.event_bus.publish(
        kind="start",
        text="条目已启动",
        service_id="demo-web",
        source="supervisor",
        plugin_id="apphub-services",
        data={"mode": "server"},
        level="info",
    )
    rows = env.provider.query(service_id="demo-web")
    assert len(rows) == 1
    item = rows[0]
    assert item["seq"] == published["seq"]
    assert item["at"] == published["at"]
    assert item["service_id"] == "demo-web"
    assert item["source"] == "supervisor"
    assert item["plugin_id"] == "apphub-services"
    assert item["kind"] == "start"
    assert item["text"] == "条目已启动"
    assert item["level"] == "info"
    assert item["data"] == {"mode": "server"}

    # 插件自身 emit_event 也必须写成 source/plugin_id = 本插件
    env.ctx.emit_event("ready", "事件日志插件准备完毕")
    own = env.provider.query(source=PLUGIN_ID)
    assert len(own) == 1
    assert own[0]["plugin_id"] == PLUGIN_ID
    assert own[0]["kind"] == "ready"
    assert own[0]["text"] == "事件日志插件准备完毕"


# ---------------------------------------------------------------- 释放与失效
def test_dispose_releases_provider_and_closes_sqlite(tmp_path: Path, env):
    Provider = env.module.RingEventLog
    provider = Provider(
        data_dir=tmp_path / "closed-db",
        settings_getter=_settings(env, persist=True),
    )
    provider.ingest(_event(1, time.time()))
    raw_conn = provider._conn  # 测试持有连接引用，验证 close 真关闭
    assert raw_conn is not None
    provider.close()
    assert provider.closed is True
    assert provider._conn is None
    with pytest.raises(sqlite3.ProgrammingError):
        raw_conn.execute("SELECT 1")
    with pytest.raises(AppError) as ingest_exc:
        provider.ingest(_event(2, time.time()))
    assert ingest_exc.value.code == CODE_PLUGIN_STATE
    with pytest.raises(AppError) as query_exc:
        provider.query()
    assert query_exc.value.code == CODE_PLUGIN_STATE
    with pytest.raises(AppError) as clear_exc:
        provider.clear()
    assert clear_exc.value.code == CODE_PLUGIN_STATE
    # 幂等
    provider.close()


def test_plugin_dispose_is_idempotent_and_unregisters(env):
    provider = env.provider
    env.dispose()
    env.dispose()
    assert provider.closed is True
    with pytest.raises(AppError) as exc:
        provider.query()
    assert exc.value.code == CODE_PLUGIN_STATE


def test_ctx_invalid_write_methods_raise_6029(env):
    env.activation.valid = False
    with pytest.raises(AppError) as log_exc:
        env.ctx.log("info", "迟到写入")
    assert log_exc.value.code == CODE_PLUGIN_STATE
    with pytest.raises(AppError) as reg_exc:
        env.ctx.register_service("late.service", object())
    assert reg_exc.value.code == CODE_PLUGIN_STATE
    with pytest.raises(AppError) as settings_exc:
        env.ctx.get_settings()
    assert settings_exc.value.code == CODE_PLUGIN_STATE


# ---------------------------------------------------------------- 设置夹紧
def test_normalize_settings_defaults_and_clamps(env):
    normalize_settings = env.module.normalize_settings
    defaults = normalize_settings({})
    assert defaults == {
        "max_events": 300,
        "persist": False,
        "retention_days": 7,
        "auto_refresh": False,
        "refresh_interval_s": 3,
    }
    clamped = normalize_settings(
        {
            "max_events": 1,
            "persist": "yes",
            "retention_days": 999,
            "auto_refresh": 1,
            "refresh_interval_s": 0,
        }
    )
    assert clamped == {
        "max_events": 100,
        "persist": True,
        "retention_days": 90,
        "auto_refresh": True,
        "refresh_interval_s": 2,
    }
