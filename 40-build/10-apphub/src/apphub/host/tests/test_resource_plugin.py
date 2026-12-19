"""资源监控插件后端集成测试：真实内核对象 + 真实 ModuleLoader + 插件 router。

不依赖 `PluginRuntime`（由其他任务负责），用的都是宿主真实组件：
`OwnerRegistry` / `RouteRegistry` / `ServiceRegistry` / `CapabilityRegistry` /
`SlotRegistry` / `EventBus` / `SettingsHub` / `PluginContext` / `ModuleLoader`。
外发上报走本机临时 HTTP 服务（127.0.0.1 随机端口），不访问外网。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.manifest import load_manifest_file
from apphub.application.pluginhost.registry import (
    OwnerRegistry,
    RouteRegistry,
    ServiceRegistry,
)
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.plugin_sdk import (
    SERVICE_SERVICE_SUMMARY,
    AppError,
    envelope,
)

PLUGIN_ID = "apphub-resource"
PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / PLUGIN_ID
PY_ENTRY = "py/apphub_resource_lib/plugin.py"

# 确定性快照：让 payload 断言不随本机真实硬件变化。
SNAPSHOT = {
    "cpu": {"cores": 4, "usage_percent": 25.0},
    "mem": {"total_mb": 8192, "avail_mb": 4096, "used_percent": 50},
    "disk": {"total_gb": 256, "used_gb": 64, "used_percent": 25},
    "gpu": None,
    "net": {
        "iface": "eth0",
        "ip": "192.0.2.9",
        "rx_mbps": 1.2,
        "tx_mbps": 0.4,
        "window_s": 2.0,
        "rx_mb": 100,
        "tx_mb": 20,
    },
}


class _MinimalHost:
    """PluginContext 依赖的最小 host 面（字段与 `plugin_runtime` 对齐）。"""

    def __init__(self, *, host_paths, registry, settings_hub, event_bus) -> None:
        self.host_paths = dict(host_paths)
        self.registry = registry
        self.settings_hub = settings_hub
        self.event_bus = event_bus
        self.platform_facade = None

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return ("/api/resource",) if plugin_id == PLUGIN_ID else ()


class _FakeSummaryProvider:
    """模拟 `apphub-services` 注册的 `apphub.service-summary`。"""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = list(rows)
        self.calls = 0

    def extensions(self) -> list[dict]:
        self.calls += 1
        return list(self._rows)


def _build_app(router) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = 6001 if exc.status_code == 404 else 6010
        return JSONResponse(envelope(code, f"HTTP {exc.status_code}：{exc.detail}"))

    app.include_router(router, prefix="/api/resource")
    return app


def _build_kernel(root: Path) -> dict:
    """按真实内核组件装配一个最小宿主，并调用插件的 `register(ctx)`。"""
    routes = RouteRegistry()
    services = ServiceRegistry()
    capabilities = CapabilityRegistry()
    slots = SlotRegistry()
    event_bus = EventBus()
    registry = OwnerRegistry(
        routes=routes,
        services=services,
        capabilities=capabilities,
        slots=slots,
        event_bus=event_bus,
    )
    settings_hub = SettingsHub(
        root / "plugin-data",
        Credentials(root / "credentials.json"),
    )
    host_paths = {
        "config_dir": str(root / "config"),
        "data_root": str(root / "data"),
        "repo_root": str(root),
        "plugins_dir": str(root / "plugins"),
    }
    host = _MinimalHost(
        host_paths=host_paths,
        registry=registry,
        settings_hub=settings_hub,
        event_bus=event_bus,
    )
    activation = PluginActivation(PLUGIN_ID)
    ctx = PluginContext(plugin_id=PLUGIN_ID, activation=activation, host=host)
    activation.ctx = ctx

    loader = ModuleLoader()
    module = loader.load(PLUGIN_ID, PLUGIN_DIR, PY_ENTRY)
    dispose = module.register(ctx)
    return {
        "ctx": ctx,
        "activation": activation,
        "registry": registry,
        "routes": routes,
        "services": services,
        "settings_hub": settings_hub,
        "host_paths": host_paths,
        "loader": loader,
        "dispose": dispose,
    }


@pytest.fixture()
def kernel(tmp_path):
    data = _build_kernel(tmp_path)
    try:
        yield data
    finally:
        data["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=data["dispose"])
        data["loader"].unload(PLUGIN_ID)


def _reporter_of(kernel: dict):
    """从已登记的 daemon 阶段回调里取插件创建的 reporter（回调是 bound method）。"""
    callbacks = kernel["registry"].phase_callbacks("daemon")
    for item in callbacks:
        reporter = getattr(item.callback, "__self__", None)
        if reporter is not None and hasattr(reporter, "state"):
            return reporter
    raise AssertionError("daemon 回调里应有 ResourceReporter 的绑定方法")


class _UpstreamHandler(BaseHTTPRequestHandler):
    """本机临时上报接收端：记录请求并回统一信封 `code=0`。"""

    requests: list[dict] = []

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定方法名
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        type(self).requests.append(
            {
                "path": self.path,
                "token": self.headers.get("X-Service-Token", ""),
                "body": json.loads(raw.decode("utf-8")),
            }
        )
        response = json.dumps({"code": 0, "data": {"received": True}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format, *args):  # noqa: A002 - 静默测试日志
        return


@pytest.fixture()
def upstream():
    _UpstreamHandler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base_url, _UpstreamHandler.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


# ---------------------------------------------------------------- manifest


def test_manifest_parses_and_matches_contract():
    manifest = load_manifest_file(
        PLUGIN_DIR / "manifest.json",
        dir_name="apphub-resource@1.0.3",
        check_entry_files=False,
    )
    assert manifest.id == "apphub-resource"
    assert manifest.name == "资源监控"
    assert manifest.version == "1.0.3"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == ("net.outbound",)
    assert manifest.entries == {
        "python": "py/apphub_resource_lib/plugin.py",
        "web": "web/index.mjs",
    }

    nav = manifest.contributes["nav"]
    assert len(nav) == 1
    assert nav[0].path == "/resource"
    assert nav[0].label == "资源"
    assert nav[0].icon == "cpu"
    assert nav[0].order == 40

    routes = manifest.contributes["routes"]
    assert len(routes) == 1
    assert routes[0].path == "/resource"
    assert routes[0].title == "资源"
    assert routes[0].keywords == ("上报", "心跳")
    assert routes[0].mode == "component"
    assert routes[0].component_export == "default"
    assert routes[0].keep_alive is True

    tabs = manifest.contributes["settingsTabs"]
    assert len(tabs) == 1
    assert tabs[0].id == PLUGIN_ID
    assert tabs[0].title == "资源监控"
    assert tabs[0].icon == "cpu"
    assert tabs[0].order == 40
    assert tabs[0].mode == "component"
    assert tabs[0].component_export == "Settings"
    # 自定义组件走原业务端点，不给 schema
    assert tabs[0].schema is None

    assert not manifest.contributes.get("slots")
    assert not manifest.contributes.get("capabilities")


# ---------------------------------------------------------------- 注册与路由


def test_register_binds_official_prefix_and_equal_three_routes(kernel):
    routes = kernel["routes"]
    entry = routes.get("/api/resource")
    assert entry is not None, "register(ctx) 必须绑定 /api/resource 官方槽前缀"
    router, owner = entry
    assert owner == PLUGIN_ID
    assert routes.owner_of("/api/resource") == PLUGIN_ID

    actual = set()
    for route in router.routes:
        for method in getattr(route, "methods", ()) or ():
            if method == "HEAD":
                continue
            actual.add((method, route.path))
    assert actual == {
        ("GET", "/"),
        ("PUT", "/config"),
        ("POST", "/report"),
    }


def test_get_view_through_bound_router(kernel):
    router, _owner = kernel["routes"].get("/api/resource")
    client = TestClient(_build_app(router))

    body = client.get("/api/resource/").json()

    assert body["code"] == 0, body
    data = body["data"]
    assert set(data) == {"config", "payload", "report"}
    assert data["config"]["enabled"] is False
    assert data["config"]["token_set"] is False
    assert "token" not in data["config"]
    assert data["payload"]["node_id"]
    assert data["report"]["running"] is False


# ---------------------------------------------------------------- 默认值口径


def test_services_yaml_resource_report_is_used_when_settings_file_absent(tmp_path):
    root = tmp_path / "yaml-defaults"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "services.yaml").write_text(
        "\n".join(
            [
                "resource_report:",
                "  enabled: true",
                "  url: http://127.0.0.1:18008/api/resources/heartbeat",
                "  token: from-yaml",
                "  node_id: node-yaml",
                "  role: 部署中枢",
                "  interval_s: 15",
                "  include_services: false",
            ]
        ),
        encoding="utf-8",
    )

    data = _build_kernel(root)
    try:
        router, _owner = data["routes"].get("/api/resource")
        client = TestClient(_build_app(router))
        config = client.get("/api/resource/").json()["data"]["config"]

        assert config["enabled"] is True
        assert config["url"] == "http://127.0.0.1:18008/api/resources/heartbeat"
        assert config["node_id"] == "node-yaml"
        assert config["role"] == "部署中枢"
        assert config["interval_s"] == 15
        assert config["include_services"] is False
        assert config["token_set"] is True
        assert "token" not in config
    finally:
        data["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=data["dispose"])
        data["loader"].unload(PLUGIN_ID)


def test_invalid_or_missing_services_yaml_falls_back_to_defaults(tmp_path):
    # 缺文件：默认值
    missing = _build_kernel(tmp_path / "no-yaml")
    try:
        router, _owner = missing["routes"].get("/api/resource")
        config = TestClient(_build_app(router)).get("/api/resource/").json()["data"]["config"]
        assert config["enabled"] is False
        assert config["interval_s"] == 10
        assert config["include_services"] is True
        assert config["role"]
    finally:
        missing["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=missing["dispose"])
        missing["loader"].unload(PLUGIN_ID)

    # 段内非法（周期越界）：整段回退默认并关闭上报
    invalid_root = tmp_path / "bad-yaml"
    (invalid_root / "config").mkdir(parents=True)
    (invalid_root / "config" / "services.yaml").write_text(
        "resource_report:\n  enabled: true\n  interval_s: 0.5\n",
        encoding="utf-8",
    )
    invalid = _build_kernel(invalid_root)
    try:
        router, _owner = invalid["routes"].get("/api/resource")
        config = TestClient(_build_app(router)).get("/api/resource/").json()["data"]["config"]
        assert config["enabled"] is False
        assert config["interval_s"] == 10
    finally:
        invalid["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=invalid["dispose"])
        invalid["loader"].unload(PLUGIN_ID)


def test_settings_file_wins_over_services_yaml(tmp_path):
    root = tmp_path / "file-wins"
    config_dir = root / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "services.yaml").write_text(
        "resource_report:\n  role: yaml-role\n  enabled: true\n",
        encoding="utf-8",
    )
    (config_dir / "resource-report.json").write_text(
        json.dumps({"role": "file-role", "enabled": False}),
        encoding="utf-8",
    )

    data = _build_kernel(root)
    try:
        router, _owner = data["routes"].get("/api/resource")
        config = TestClient(_build_app(router)).get("/api/resource/").json()["data"]["config"]
        assert config["role"] == "file-role"
        assert config["enabled"] is False
    finally:
        data["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=data["dispose"])
        data["loader"].unload(PLUGIN_ID)


# ---------------------------------------------------------------- 上报与服务摘要


def _configure_for_report(client: TestClient, base_url: str, **extra) -> None:
    patch = {
        "enabled": True,
        "url": f"{base_url}/api/resources/heartbeat",
        "token": "t0ken",
        "node_id": "znode",
        "role": "部署中枢",
        "interval_s": 30,
        "include_services": True,
    }
    patch.update(extra)
    body = client.put("/api/resource/config", json=patch).json()
    assert body["code"] == 0, body


def test_report_without_service_plugin_has_network_but_no_deploy_summary(kernel, upstream):
    base_url, received = upstream
    router, _owner = kernel["routes"].get("/api/resource")
    client = TestClient(_build_app(router))
    _configure_for_report(client, base_url)

    reporter = _reporter_of(kernel)
    reporter._probe = lambda: SNAPSHOT

    assert kernel["ctx"].get_service(SERVICE_SERVICE_SUMMARY) is None
    preview = reporter.preview()
    keys = [item["key"] for item in preview["extensions"]]
    assert "deploy_summary" not in keys
    assert keys == ["net_ip", "net_iface", "net_rate"]
    assert preview["cpu"] == SNAPSHOT["cpu"]
    assert preview["mem"] == SNAPSHOT["mem"]
    assert preview["disk"] == SNAPSHOT["disk"]
    assert preview["net"] == SNAPSHOT["net"]

    result = reporter.report_once(force=True)

    assert result["ok"] is True, result
    assert len(received) == 1
    sent = received[0]
    assert sent["path"] == "/api/resources/heartbeat"
    assert sent["token"] == "t0ken"
    body = sent["body"]
    assert body["node_id"] == "znode"
    assert body["role"] == "部署中枢"
    assert body["cpu"] == SNAPSHOT["cpu"]
    assert body["mem"] == SNAPSHOT["mem"]
    assert body["disk"] == SNAPSHOT["disk"]
    sent_keys = [item["key"] for item in body["extensions"]]
    assert "deploy_summary" not in sent_keys
    assert sent_keys == ["net_ip", "net_iface", "net_rate"]


def test_include_services_false_omits_extensions_even_with_network(kernel, upstream):
    base_url, received = upstream
    router, _owner = kernel["routes"].get("/api/resource")
    client = TestClient(_build_app(router))
    _configure_for_report(client, base_url, include_services=False)

    reporter = _reporter_of(kernel)
    reporter._probe = lambda: SNAPSHOT

    assert "extensions" not in reporter.preview()

    result = reporter.report_once(force=True)
    assert result["ok"] is True
    assert len(received) == 1
    assert "extensions" not in received[0]["body"]


def test_service_summary_provider_extensions_enter_payload(kernel):
    router, _owner = kernel["routes"].get("/api/resource")
    client = TestClient(_build_app(router))
    fake = _FakeSummaryProvider(
        [{"key": "deploy_summary", "label": "条目", "unit": "", "value": "3 个条目 · 2 运行 · 1 值守"}]
    )
    # 模拟服务插件：资源插件激活后该服务才注册，extensions 回调按调用时动态取
    kernel["ctx"].register_service(SERVICE_SERVICE_SUMMARY, fake)
    reporter = _reporter_of(kernel)
    reporter._probe = lambda: SNAPSHOT

    preview = reporter.preview()
    assert [item["key"] for item in preview["extensions"]] == [
        "deploy_summary",
        "net_ip",
        "net_iface",
        "net_rate",
    ]
    assert preview["extensions"][0]["value"] == "3 个条目 · 2 运行 · 1 值守"
    assert fake.calls == 1

    # include_services=false：build_payload 整段不加 extensions（沿用 reporter 原行为）
    client.put("/api/resource/config", json={"include_services": False})
    assert "extensions" not in reporter.preview()


# ---------------------------------------------------------------- 生命周期


def test_daemon_phase_starts_reporter_and_dispose_stops_and_unbinds(kernel):
    registry = kernel["registry"]
    routes = kernel["routes"]

    callbacks = registry.phase_callbacks("daemon")
    # 两个 daemon 回调：启动上报线程 + 启动 GPU 利用率后台采样
    assert len(callbacks) >= 1
    assert all(item.owner == PLUGIN_ID for item in callbacks)
    reporter = _reporter_of(kernel)
    assert reporter.state()["running"] is False

    # 宿主 run_startup_phases 会依次调用这些回调
    for item in callbacks:
        item.callback()
    assert reporter.state()["running"] is True

    warnings_out = registry.dispose_owner(PLUGIN_ID, plugin_dispose=kernel["dispose"])

    assert warnings_out == []
    assert reporter.state()["running"] is False
    assert routes.get("/api/resource") is None
    assert routes.owner_of("/api/resource") == ""
    assert registry.phase_callbacks("daemon") == []
    # dispose 幂等：重复调用不抛错（宿主先调 register 返回值再跑 on_dispose 的场景）
    kernel["dispose"]()
    kernel["dispose"]()


def test_first_activation_persists_manifest_defaults_once_and_keeps_user_file(tmp_path):
    """Task 4.1：文件不存在时从 services.yaml 的 resource_report 读一次并落盘；已有文件不覆盖。"""
    from apphub.plugin_sdk import ResourceReportConfig

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "services.yaml").write_text(
        "resource_report:\n  enabled: false\n  role: 测试节点\n  interval_s: 15\n",
        encoding="utf-8",
    )
    first = _build_kernel(tmp_path)
    try:
        settings_path = config_dir / "resource-report.json"
        assert settings_path.is_file(), "首次激活应把默认值落盘"
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        assert saved["role"] == "测试节点"
        assert saved["interval_s"] == 15
        assert saved["enabled"] is False
    finally:
        first["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=first["dispose"])
        first["loader"].unload(PLUGIN_ID)

    # 用户改过文件后再次激活：不得用清单默认值覆盖
    settings_path = config_dir / "resource-report.json"
    user_payload = {
        "enabled": True,
        "url": "http://127.0.0.1:9/api/resources/heartbeat",
        "token": "token-1",
        "node_id": "node-a",
        "role": "用户改过",
        "interval_s": 5,
        "include_services": False,
    }
    settings_path.write_text(json.dumps(user_payload, ensure_ascii=False), encoding="utf-8")
    before = settings_path.read_text(encoding="utf-8")
    second = _build_kernel(tmp_path)
    try:
        assert settings_path.read_text(encoding="utf-8") == before
        from apphub_resource_lib.telemetry.settings import ResourceSettings

        loaded = ResourceSettings(settings_path, ResourceReportConfig())
        assert loaded.get().role == "用户改过"
        assert loaded.get().enabled is True
    finally:
        second["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=second["dispose"])
        second["loader"].unload(PLUGIN_ID)


def test_first_activation_does_not_persist_env_token(tmp_path, monkeypatch):
    """环境变量注入的令牌只用于生效值，首次默认落盘不得把它写进 resource-report.json。"""
    monkeypatch.setenv("APPHUB_RESOURCE_TOKEN", "secret-from-env")
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "services.yaml").write_text(
        "resource_report:\n  token: from-yaml\n  role: 节点甲\n  interval_s: 15\n",
        encoding="utf-8",
    )

    data = _build_kernel(tmp_path)
    try:
        settings_path = config_dir / "resource-report.json"
        assert settings_path.is_file(), "首次激活应把默认值落盘"
        saved_text = settings_path.read_text(encoding="utf-8")
        assert "secret-from-env" not in saved_text
        saved = json.loads(saved_text)
        assert saved["token"] == "from-yaml"
        assert saved["role"] == "节点甲"

        router, _owner = data["routes"].get("/api/resource")
        config = TestClient(_build_app(router)).get("/api/resource/").json()["data"]["config"]
        assert config["token_set"] is True, "生效配置应看到 env 注入的令牌"
        assert "token" not in config
    finally:
        data["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=data["dispose"])
        data["loader"].unload(PLUGIN_ID)
