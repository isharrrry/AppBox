"""apphub-services 插件后端集成测试（P3 Task 3.2 / 3.3）。

用真实内核对象组装最小宿主（OwnerRegistry 全套 + SettingsHub + 最小 host），
经 ModuleLoader 加载插件入口并调 `register(ctx)`。平台实现换成内存假件，
避免测试真的扫描端口或拉起进程。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.adapters.inbound.pluginhost.route_slots import RouteSlotRegistry, mount_slot_routes
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.pluginhost.registry import OwnerRegistry, RouteRegistry, ServiceRegistry
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.models import ListeningPort
from apphub.plugin_sdk import AppError, envelope
from apphub.plugin_sdk.ports import (
    SERVICE_SERVICE_CONTROL,
    SERVICE_SERVICE_OVERLAY_SOURCE,
    SERVICE_SERVICE_SUMMARY,
    ServiceControlPort,
    ServiceSummaryProvider,
)

APP_ROOT = Path(__file__).resolve().parents[4]
PLUGIN_ID = "apphub-services"
PLUGIN_DIR = APP_ROOT / "plugins" / PLUGIN_ID
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
PYTHON_ENTRY = "py/apphub_services_lib/plugin.py"

PREFIXES = (
    "/api/services",
    "/api/ports",
    "/api/groups",
    "/api/tick",
    "/api/config",
    "/api/admin/services",
    "/api/legends",
)

BASELINE = """\
tick_interval_s: 60
services:
  - id: demo
    label: 演示条目
    group: 演示
    default_mode: run
    watchdog: false
    modes:
      run:
        label: 直接启动
        cwd: .
        cmd: echo hi
        ports: [5085]
"""


# ---------------------------------------------------------------- 假平台


class _FakePorts:
    def __init__(self) -> None:
        self.entries: list[ListeningPort] = []

    def list_listening(self) -> list[ListeningPort]:
        return list(self.entries)


class _FakeProcessControl:
    graceful_supported = True

    def is_alive(self, pid: int) -> bool:
        return False

    def descendant_pids(self, pid: int) -> set[int]:
        return set()

    def terminate_tree(self, pid: int, *, force: bool) -> bool:
        return True

    def name_of(self, pid: int) -> str:
        return ""

    def start_time_of(self, pid: int) -> float | None:
        return None


class _FakePlatform:
    name = "fake"

    def __init__(self) -> None:
        self.ports = _FakePorts()
        self.processes = _FakeProcessControl()

    def build_command(self, cmd: str):
        return cmd

    def spawn_kwargs(self) -> dict:
        return {}

    def focus_window(self, pid: int) -> bool:
        return False

    def open_url(self, url: str) -> bool:
        return False


class _FakePlatformFacade:
    """`ctx.platform` 最小门面：只用于验证回调注入与空结果语义。"""

    def __init__(self) -> None:
        self.icon_calls: list[tuple[str, str]] = []

    def pick_path(self, kind: str = "file"):
        return {"path": "", "cancelled": True, "reason": ""}

    def icon_for_cmd(self, cmd: str, cwd: str = ""):
        self.icon_calls.append((cmd, cwd))
        return None

    def image_file_bytes(self, path: str):
        return None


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
        self.platform_facade = _FakePlatformFacade()
        self.routes = RouteRegistry()
        self.services = ServiceRegistry()
        self.capabilities = CapabilityRegistry()
        self.slots = SlotRegistry()
        self.event_bus = EventBus()
        self.registry = OwnerRegistry(
            routes=self.routes,
            services=self.services,
            capabilities=self.capabilities,
            slots=self.slots,
            event_bus=self.event_bus,
        )

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return PREFIXES if plugin_id == PLUGIN_ID else ()


@pytest.fixture
def make_plugin(tmp_path: Path, monkeypatch):
    """工厂夹具：按需注册插件，返回包含内核句柄的 bundle，并负责回收。"""
    created: list[SimpleNamespace] = []

    def _make(*, watchdog: bool = False):
        for name in (
            "APPHUB_TICK_S",
            "DEPLOYHUB_TICK_S",
            "APPHUB_WATCHDOG",
            "DEPLOYHUB_WATCHDOG",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("APPHUB_WATCHDOG", "1" if watchdog else "0")

        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "services.yaml").write_text(BASELINE, encoding="utf-8")

        host = _MinimalHost(tmp_path)
        manifest = load_manifest_file(
            MANIFEST_PATH,
            dir_name=f"{PLUGIN_ID}@1.0.1",
            check_entry_files=False,
        )
        host.settings_hub.register_schema(PLUGIN_ID, manifest.settings_tabs[0].schema)

        loader = ModuleLoader()
        module = loader.load(PLUGIN_ID, PLUGIN_DIR, PYTHON_ENTRY)
        fake_platform = _FakePlatform()
        # register 内 `from .outbound.platform import make_platform` 在模块全局里查，
        # 这里替换模块属性即可把真实平台换成内存假件。
        monkeypatch.setattr(module, "make_platform", lambda: fake_platform)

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
            platform=fake_platform,
            facade=host.platform_facade,
            manifest=manifest,
            registry=host.registry,
            routes=host.routes,
            services=host.services,
            capabilities=host.capabilities,
            event_bus=host.event_bus,
            settings_hub=host.settings_hub,
            tmp_path=tmp_path,
        )
        created.append(bundle)
        return bundle

    try:
        yield _make
    finally:
        for bundle in reversed(created):
            bundle.registry.dispose_owner(PLUGIN_ID, plugin_dispose=bundle.dispose)
            bundle.loader.unload(PLUGIN_ID)


def _run_phase(bundle, phase: str) -> None:
    for callback in bundle.registry.phase_callbacks(phase):
        callback.callback()


def _services_client(bundle) -> TestClient:
    """只挂 `/api/services` 一个槽的快速客户端（验证事件桥与目录接口）。"""
    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    router, _owner = bundle.routes.get("/api/services")
    app.include_router(router, prefix="/api/services")
    return TestClient(app)


# ---------------------------------------------------------------- manifest


def test_manifest_declares_services_contract():
    manifest = load_manifest_file(
        MANIFEST_PATH,
        dir_name=f"{PLUGIN_ID}@1.0.1",
        check_entry_files=False,
    )
    assert manifest.schema == 1
    assert manifest.id == PLUGIN_ID
    assert manifest.name == "服务和进程"
    assert manifest.version == "1.0.1"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == (
        "process.manage",
        "process.kill-any",
        "fs.host-read",
        "fs.host-write",
    )
    assert manifest.entries == {"python": PYTHON_ENTRY, "web": "web/index.mjs"}

    assert [(item.path, item.label, item.icon, item.order) for item in manifest.nav] == [
        ("/", "服务", "layers", 0.0),
        ("/ports", "进程", "pulse", 20.0),
    ]
    assert [(r.path, r.title, r.component_export, r.keep_alive) for r in manifest.routes] == [
        ("/", "服务", "default", True),
        # 备用入口始终存在：首页被其它插件占用时，全局搜索仍可跳到服务页。
        ("/services", "服务", "default", True),
        ("/ports", "进程", "Ports", True),
    ]
    assert manifest.routes[2].keywords == ("端口", "端口占用")

    assert len(manifest.settings_tabs) == 1
    tab = manifest.settings_tabs[0]
    assert (tab.id, tab.title, tab.icon, tab.order, tab.component_export) == (
        PLUGIN_ID,
        "服务和进程",
        "layers",
        10.0,
        "Settings",
    )
    fields = tab.schema["fields"]
    assert fields["tick_interval_s"]["type"] == "number"
    assert (fields["tick_interval_s"]["min"], fields["tick_interval_s"]["max"]) == (1, 60)
    assert fields["log_keep_days"]["default"] == 0 and fields["log_keep_days"]["min"] == 0
    assert fields["port_labels"]["type"] == "array"
    assert fields["process_labels"]["type"] == "array"
    assert fields["ui_poll_s"]["default"] == 2
    assert (fields["ui_poll_s"]["min"], fields["ui_poll_s"]["max"]) == (1, 30)

    slots = {(s.slot, s.mode, s.priority, s.component_export) for s in manifest.slots}
    assert slots == {
        ("shell.topbar.status", "append", 10.0, "TopbarStatus"),
        ("shell.topbar.actions", "append", 20.0, "TopbarActions"),
    }

    caps = {(c.object, c.action, c.dangerous) for c in manifest.capabilities}
    assert caps == {
        ("service", "list", False),
        ("service", "start", False),
        ("service", "stop", False),
        ("service", "logs", False),
        ("port", "list", False),
    }
    assert (PLUGIN_DIR / PYTHON_ENTRY).is_file()


# ---------------------------------------------------------------- 注册与路由


def test_register_binds_seven_prefixes_and_26_routes(make_plugin):
    bundle = make_plugin()
    routes = bundle.routes
    total = 0
    for prefix in PREFIXES:
        entry = routes.get(prefix)
        assert entry is not None, f"未绑定官方槽前缀 {prefix}"
        router, owner = entry
        assert owner == PLUGIN_ID
        total += len(router.routes)
    assert total == 26
    assert routes.all_prefixes() == {prefix: PLUGIN_ID for prefix in PREFIXES}


def test_capabilities_registered_and_invoked(make_plugin):
    bundle = make_plugin()
    entries = bundle.capabilities.list_entries(owner=PLUGIN_ID)
    assert {entry.fqn for entry in entries} == {
        "apphub:apphub-services:service.list",
        "apphub:apphub-services:service.start",
        "apphub:apphub-services:service.stop",
        "apphub:apphub-services:service.logs",
        "apphub:apphub-services:port.list",
    }
    assert all(entry.dangerous is False for entry in entries)

    catalog = bundle.capabilities.invoke("apphub:apphub-services:service.list", {}, False)
    assert [item["id"] for item in catalog["services"]] == ["demo"]
    assert catalog["services"][0]["status"] == "stopped"
    assert str(catalog["repo_root"])

    ports = bundle.capabilities.invoke("apphub:apphub-services:port.list", {}, False)
    assert isinstance(ports, list)

    with pytest.raises(AppError) as excinfo:
        bundle.capabilities.invoke("apphub:apphub-services:service.start", {}, False)
    assert excinfo.value.code == 6010

    # logs 的 lines 被夹紧到 10..5000：非法行数不报错，按默认 200 处理
    logs = bundle.capabilities.invoke(
        "apphub:apphub-services:service.logs",
        {"service_id": "demo", "lines": "not-a-number"},
        False,
    )
    assert logs["service_id"] == "demo"
    assert set(logs) >= {"service_id", "path", "text"}


def test_cross_plugin_service_ports(make_plugin):
    bundle = make_plugin()
    control = bundle.services.get(SERVICE_SERVICE_CONTROL)
    summary = bundle.services.get(SERVICE_SERVICE_SUMMARY)
    assert control is not None and isinstance(control, ServiceControlPort)
    assert summary is not None and isinstance(summary, ServiceSummaryProvider)

    assert control.is_running("demo") is False
    assert control.is_running("no-such-id") is False
    health = control.health()
    assert health == {"running": False, "interval_s": 60.0}

    reloaded = control.reload_from_overlay()
    assert reloaded == {"reloaded": True, "services": 1}

    extensions = summary.extensions()
    assert extensions == [
        {
            "key": "deploy_summary",
            "label": "条目",
            "unit": "",
            "value": "1 个条目 · 0 运行 · 0 值守",
        }
    ]


def test_overlay_source_is_merged_and_reload_is_cached(make_plugin):
    """应用托管覆盖层（`apphub.service-overlay-source`）合入清单；签名不变时不重复解析。"""
    from apphub.application.shared.models import ModeSpec, ServiceSpec

    bundle = make_plugin()
    control = bundle.services.get(SERVICE_SERVICE_CONTROL)
    calls = {"augment": 0}

    class _Overlay:
        def augment_specs(self, base_specs):
            calls["augment"] += 1
            extra = ServiceSpec(
                id="from-app",
                label="应用托管条目",
                group="应用",
                note="",
                modes={
                    "run": ModeSpec(
                        key="run",
                        label="运行",
                        cwd=str(bundle.tmp_path),
                        cmd="echo hi",
                        ports=(),
                    )
                },
                default_mode="run",
            )
            return list(base_specs) + [extra]

        def overlay_signature(self):
            return (1, 1.0)

    bundle.registry.register_service(PLUGIN_ID, SERVICE_SERVICE_OVERLAY_SOURCE, _Overlay())

    first = control.reload_from_overlay()
    assert first == {"reloaded": True, "services": 2}
    catalog = bundle.capabilities.invoke("apphub:apphub-services:service.list", {}, False)
    assert [item["id"] for item in catalog["services"]] == ["demo", "from-app"]
    assert calls["augment"] == 1

    # 清单与覆盖层签名都没变：第二次直接命中缓存，不重新解析/合入
    second = control.reload_from_overlay()
    assert second == {"reloaded": True, "services": 2}
    assert calls["augment"] == 1


# ---------------------------------------------------------------- 阶段与看门狗


def test_phases_registered_and_watchdog_starts_after_reconcile(make_plugin):
    bundle = make_plugin(watchdog=True)
    control = bundle.services.get(SERVICE_SERVICE_CONTROL)

    recover = bundle.registry.phase_callbacks("recover")
    daemon = bundle.registry.phase_callbacks("daemon")
    assert [cb.owner for cb in recover] == [PLUGIN_ID]
    assert [cb.owner for cb in daemon] == [PLUGIN_ID]
    assert [cb.phase for cb in bundle.registry.phase_callbacks("recover")] == ["recover"]

    # 阶段顺序由 OwnerRegistry 保证：recover → reconcile → daemon。
    order: list[str] = []
    bundle.registry.on_phase("test-probe", "reconcile", lambda: order.append("reconcile"))
    assert control.health()["running"] is False

    _run_phase(bundle, "recover")
    _run_phase(bundle, "reconcile")
    # reconcile 跑完时看门狗还没起
    assert order == ["reconcile"]
    assert control.health()["running"] is False

    _run_phase(bundle, "daemon")
    assert control.health()["running"] is True
    assert control.health()["interval_s"] == 60.0

    # dispose 幂等，且停掉看门狗线程
    bundle.dispose()
    bundle.dispose()
    assert control.health()["running"] is False


def test_daemon_interval_priority_and_log_cleanup(make_plugin, monkeypatch):
    bundle = make_plugin(watchdog=False)
    control = bundle.services.get(SERVICE_SERVICE_CONTROL)

    logs_dir = bundle.tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    old_log = logs_dir / "demo-run-2020-01-01.log"
    fresh_log = logs_dir / "demo-run-2999-01-01.log"
    old_log.write_text("old\n", encoding="utf-8")
    fresh_log.write_text("new\n", encoding="utf-8")

    bundle.settings_hub.save(PLUGIN_ID, {"log_keep_days": 1, "tick_interval_s": 5})
    _run_phase(bundle, "daemon")
    assert not old_log.exists()
    assert fresh_log.exists()
    assert control.health() == {"running": False, "interval_s": 5.0}

    # 环境变量优先级高于插件设置与清单
    monkeypatch.setenv("APPHUB_TICK_S", "7")
    _run_phase(bundle, "daemon")
    assert control.health()["interval_s"] == 7.0


# ---------------------------------------------------------------- 事件桥与设置


def test_memory_store_events_flow_to_event_bus(make_plugin):
    bundle = make_plugin()
    client = _services_client(bundle)
    body = client.post("/api/services/demo/watchdog", json={"enabled": True}).json()
    assert body["code"] == 0
    assert body["data"]["watchdog"] is True

    diagnostics = bundle.event_bus.diagnostics()
    matched = [item for item in diagnostics if item["kind"] == "watchdog" and item["service_id"] == "demo"]
    assert len(matched) == 1
    event = matched[0]
    assert event["source"] == PLUGIN_ID
    assert event["plugin_id"] == PLUGIN_ID
    assert "值守已开启" in event["text"]


def test_settings_labels_are_read_live_by_port_view(make_plugin):
    bundle = make_plugin()
    bundle.platform.ports.entries.append(
        ListeningPort(port=3389, pid=4001, process_name="node.exe", command="", address="127.0.0.1")
    )

    rows = bundle.capabilities.invoke("apphub:apphub-services:port.list", {}, False)
    row = next(item for item in rows if item["port"] == 3389)
    assert (row["source"], row["owner"]) == ("label", "Windows 远程桌面")

    bundle.settings_hub.save(PLUGIN_ID, {"port_labels": [{"match": "3389", "name": "自定远程"}]})
    rows = bundle.capabilities.invoke("apphub:apphub-services:port.list", {}, False)
    row = next(item for item in rows if item["port"] == 3389)
    assert (row["source"], row["owner"]) == ("label", "自定远程")

    # 端口标签清空后落到进程名标签
    bundle.settings_hub.save(PLUGIN_ID, {"port_labels": []})
    rows = bundle.capabilities.invoke("apphub:apphub-services:port.list", {}, False)
    row = next(item for item in rows if item["port"] == 3389)
    assert (row["source"], row["owner"]) == ("process", "Node.js 运行时")

    # 进程标签也清空后落到「清单外」
    bundle.settings_hub.save(PLUGIN_ID, {"process_labels": []})
    rows = bundle.capabilities.invoke("apphub:apphub-services:port.list", {}, False)
    row = next(item for item in rows if item["port"] == 3389)
    assert (row["source"], row["owner"]) == ("other", "")


# ---------------------------------------------------------------- 释放


def test_dispose_owner_unbinds_everything_and_stops_watchdog(make_plugin):
    bundle = make_plugin(watchdog=True)
    control = bundle.services.get(SERVICE_SERVICE_CONTROL)
    _run_phase(bundle, "daemon")
    assert control.health()["running"] is True

    bundle.registry.dispose_owner(PLUGIN_ID, plugin_dispose=bundle.dispose)

    for prefix in PREFIXES:
        assert bundle.routes.get(prefix) is None
        assert bundle.routes.owner_of(prefix) == ""
    assert bundle.services.get(SERVICE_SERVICE_CONTROL) is None
    assert bundle.services.get(SERVICE_SERVICE_SUMMARY) is None
    assert bundle.capabilities.list_entries(owner=PLUGIN_ID) == []
    assert bundle.registry.phase_callbacks("recover") == []
    assert bundle.registry.phase_callbacks("daemon") == []
    assert control.health()["running"] is False


def test_tick_endpoint_works_without_watchdog_thread(make_plugin):
    bundle = make_plugin(watchdog=False)
    router, _owner = bundle.routes.get("/api/tick")
    app = FastAPI()
    app.include_router(router, prefix="/api/tick")
    body = TestClient(app).post("/api/tick/").json()
    assert body["code"] == 0
    assert body["data"]["busy"] is False
    # 没有可秒退的进程时，tick 不产生变化
    assert body["data"]["changed"] == []


# ---------------------------------------------------------------- 槽位无尾斜杠


def test_slot_dispatch_handles_no_trailing_slash_and_returns_6025_when_unbound(make_plugin):
    """经真实 `SlotPrefixRoute` 分发：`/api/services`（无尾斜杠）直接 200 envelope，绝不 307。"""
    bundle = make_plugin(watchdog=False)
    slot_registry = RouteSlotRegistry()
    for prefix in PREFIXES:
        router, _owner = bundle.routes.get(prefix)
        slot_registry.bind(prefix, router, PLUGIN_ID)

    class _Runtime:
        def plugin_state(self, plugin_id: str) -> str:
            return "active" if plugin_id == PLUGIN_ID else ""

    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(envelope(6001 if exc.status_code == 404 else 6010, f"HTTP {exc.status_code}"))

    mount_slot_routes(app, registry=slot_registry, runtime=_Runtime(), official_prefixes=PREFIXES)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/api/services", follow_redirects=False)
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert [item["id"] for item in body["data"]["services"]] == ["demo"]

    config = client.get("/api/config", follow_redirects=False)
    assert config.status_code == 200
    assert config.json()["code"] == 0

    tick = client.post("/api/tick", follow_redirects=False)
    assert tick.status_code == 200
    assert tick.json()["code"] == 0

    # 模拟插件禁用/卸载：前缀解绑后回 6025（仍不是 307）
    slot_registry.unbind_owner(PLUGIN_ID)
    gone = client.get("/api/services", follow_redirects=False)
    assert gone.status_code == 200
    assert gone.json()["code"] == 6025
