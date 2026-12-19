"""apphub-apps 插件后端集成测试（真实内核对象 + ModuleLoader + 假 platform）。

不依赖 `PluginRuntime`（本体由其它任务维护），使用宿主真实组件：
`OwnerRegistry` / `RouteRegistry` / `ServiceRegistry` / `CapabilityRegistry` /
`SlotRegistry` / `EventBus` / `SettingsHub` / `PluginContext` / `ModuleLoader`。
重点覆盖：
- 41 条路由与 4 个官方槽前缀绑定、`apphub.service-overlay-source` 端口；
- 19 个 capability + `repo.unlocked`、危险标记与 confirm 拦截；
- 服务插件缺失时 deploy 写操作回 6025、preview 仍可算；注册 fake control 后
  `reload_from_overlay` / `stop` 被调用且写 bindings；
- reconcile 阶段恢复未完成卸载、daemon 阶段启动传输/发布、dispose 幂等清理；
- 插件包 import 白名单与 SQL 隔离（12 表只在本插件存储层访问）。
"""

from __future__ import annotations

import ast
import mimetypes
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from apphub.adapters.outbound.credentials import Credentials
from apphub.adapters.outbound.pluginhost.module_loader import ModuleLoader
from apphub.application.pluginhost.capabilities import CapabilityRegistry
from apphub.application.pluginhost.context import PluginActivation, PluginContext
from apphub.application.pluginhost.event_bus import EventBus
from apphub.application.pluginhost.manifest import parse_manifest
from apphub.application.pluginhost.registry import (
    OwnerRegistry,
    RouteRegistry,
    ServiceRegistry,
)
from apphub.application.pluginhost.settings_hub import SettingsHub
from apphub.application.pluginhost.slots import SlotRegistry
from apphub.application.shared.errors import CODE_BAD_REQUEST, AppError
from apphub.plugin_sdk import (
    CODE_PLUGIN_NOT_ENABLED,
    SERVICE_SERVICE_CONTROL,
    SERVICE_SERVICE_OVERLAY_SOURCE,
    ServiceOverlaySourcePort,
    envelope,
)

PLUGIN_ID = "apphub-apps"
PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / PLUGIN_ID
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
PY_ENTRY = "py/apphub_apps_lib/plugin.py"
OFFICIAL_PREFIXES = (
    "/api/apps",
    "/api/repositories",
    "/api/transfers",
    "/api/publishing",
)

CAPABILITY_FQNS = {
    "apphub:apphub-apps:app.deploy-bundled-plugins",
    "apphub:apphub-apps:app.list",
    "apphub:apphub-apps:app.import",
    "apphub:apphub-apps:app.open",
    "apphub:apphub-apps:app.remove-install",
    "apphub:apphub-apps:repo.get-settings",
    "apphub:apphub-apps:repo.list",
    "apphub:apphub-apps:repo.add-item",
    "apphub:apphub-apps:repo.remove-item",
    "apphub:apphub-apps:repo.refresh",
    "apphub:apphub-apps:transfer.start",
    "apphub:apphub-apps:transfer.list",
    "apphub:apphub-apps:transfer.action",
    "apphub:apphub-apps:transfer.clear",
    "apphub:apphub-apps:deploy.preview",
    "apphub:apphub-apps:deploy.add",
    "apphub:apphub-apps:deploy.remove",
    "apphub:apphub-apps:publish.status",
    "apphub:apphub-apps:publish.install",
    "apphub:apphub-apps:publish.create-share",
    "apphub:apphub-apps:repo.unlocked",
}

DANGEROUS_FQNS = {
    "apphub:apphub-apps:app.open",
    "apphub:apphub-apps:app.remove-install",
    "apphub:apphub-apps:repo.remove-item",
    "apphub:apphub-apps:transfer.clear",
    "apphub:apphub-apps:deploy.remove",
    "apphub:apphub-apps:publish.create-share",
}

BUNDLE_YAML = """\
schemaVersion: 1
appId: demo
version: "1.0.0"
services:
  - id: api
    label: Demo API
    group: 应用服务
    default_mode: run
    modes:
      run:
        executable: bin/demo.exe
        args: ["--port", "8080"]
        ports: [8080]
"""


class _FakePlatform:
    """壳 `ctx.platform` 的假实现：不依赖系统 API，图片读取走本地文件。"""

    def __init__(self) -> None:
        self.icon_cmds: list[tuple] = []

    def pick_path(self, kind: str = "file") -> str:
        return ""

    def icon_for_cmd(self, cmd: str, cwd: str = ""):
        self.icon_cmds.append((cmd, cwd))
        return None

    def image_file_bytes(self, path: str):
        target = Path(path)
        if not target.is_file():
            return None
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return target.read_bytes(), media_type


class _MinimalHost:
    """PluginContext 依赖的最小 host 面（字段与 plugin_runtime 对齐）。"""

    def __init__(self, *, host_paths, registry, settings_hub, event_bus, platform) -> None:
        self.host_paths = dict(host_paths)
        self.registry = registry
        self.settings_hub = settings_hub
        self.event_bus = event_bus
        self.platform_facade = platform

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return OFFICIAL_PREFIXES if plugin_id == PLUGIN_ID else ()


class _FakeServiceControl:
    """`apphub.service-control` 替身：记录 stop/reload 调用顺序。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.running: set[str] = set()

    def stop(self, service_id: str) -> dict:
        self.calls.append(("stop", service_id))
        self.running.discard(service_id)
        return {"id": service_id, "status": "stopped"}

    def is_running(self, service_id: str) -> bool:
        self.calls.append(("is_running", service_id))
        return service_id in self.running

    def reload_from_overlay(self) -> dict:
        self.calls.append(("reload_from_overlay",))
        return {"reloaded": True}

    def current_specs(self):
        return []


def _manifest_raw() -> dict:
    import json

    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.fixture()
def kernel(tmp_path):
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
        tmp_path / "plugin-data", Credentials(tmp_path / "credentials.json")
    )
    host_paths = {
        "config_dir": str(tmp_path / "config"),
        "data_root": str(tmp_path / "data"),
        "repo_root": str(tmp_path),
        "plugins_dir": str(tmp_path / "plugins"),
    }
    platform = _FakePlatform()
    host = _MinimalHost(
        host_paths=host_paths,
        registry=registry,
        settings_hub=settings_hub,
        event_bus=event_bus,
        platform=platform,
    )
    activation = PluginActivation(PLUGIN_ID)
    ctx = PluginContext(plugin_id=PLUGIN_ID, activation=activation, host=host)
    activation.ctx = ctx

    loader = ModuleLoader()
    module = loader.load(PLUGIN_ID, PLUGIN_DIR, PY_ENTRY)
    dispose = module.register(ctx)
    activation.dispose = dispose

    bundle = {
        "tmp": tmp_path,
        "host": host,
        "platform": platform,
        "loader": loader,
        "module": module,
        "activation": activation,
        "ctx": ctx,
        "dispose": dispose,
        "registry": registry,
        "routes": routes,
        "services": services,
        "capabilities": capabilities,
        "slots": slots,
        "db_path": tmp_path / "data" / "apphub.sqlite3",
    }
    try:
        yield bundle
    finally:
        registry.dispose_owner(PLUGIN_ID, plugin_dispose=dispose)
        loader.unload(PLUGIN_ID)


def _router_pairs(router) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or ():
            if method in ("HEAD", "OPTIONS"):
                continue
            pairs.add((method, route.path))
    return pairs


def _http_client(kernel) -> TestClient:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    for prefix in OFFICIAL_PREFIXES:
        entry = kernel["routes"].get(prefix)
        assert entry is not None, f"缺少前缀绑定：{prefix}"
        app.include_router(entry[0], prefix=prefix)
    return TestClient(app)


def _make_bundle_dir(root: Path) -> Path:
    bundle = root / "demo-bundle"
    (bundle / "bin").mkdir(parents=True, exist_ok=True)
    (bundle / "bin" / "demo.exe").write_bytes(b"MZ demo")
    (bundle / "apphub.yaml").write_text(BUNDLE_YAML, encoding="utf-8")
    return bundle


def _sql_query(db_path: Path, sql: str, params: tuple = ()):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------- manifest


def test_manifest_parses_with_expected_contributions():
    manifest = parse_manifest(_manifest_raw(), dir_name=f"{PLUGIN_ID}@1.0.0")
    assert manifest.id == PLUGIN_ID
    assert manifest.name == "应用和仓库"
    assert manifest.version == "1.0.0"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == (
        "net.outbound",
        "fs.host-write",
        "repo.credentials",
        "process.manage",
    )
    assert manifest.entries == {"python": PY_ENTRY, "web": "web/index.mjs"}

    # 2 nav（仓库带 visibleWhen）+ 2 routes + 1 settingsTab + 0 slots
    assert [item.path for item in manifest.nav] == ["/apps", "/repositories"]
    repos_nav = manifest.nav[1]
    assert repos_nav.visible_when == "apphub:apphub-apps:repo.unlocked"
    assert [item.path for item in manifest.routes] == ["/apps", "/repositories"]
    assert len(manifest.settings_tabs) == 1
    tab = manifest.settings_tabs[0]
    assert (tab.id, tab.title, tab.order, tab.mode, tab.component_export) == (
        PLUGIN_ID,
        "应用和仓库",
        60.0,
        "component",
        "Settings",
    )
    assert manifest.slots == []

    declared = {f"apphub:{PLUGIN_ID}:{item.object}.{item.action}": item for item in manifest.capabilities}
    assert set(declared) == CAPABILITY_FQNS
    assert {fqn for fqn, item in declared.items() if item.dangerous} == DANGEROUS_FQNS

    # manifest 与 plugin register 注册的 20 条完全对齐
    assert len(manifest.capabilities) == 21
    schema_fields = tab.schema.get("fields", {}) if isinstance(tab.schema, dict) else {}
    assert schema_fields["auto_deploy_plugins"]["default"] is True
    assert schema_fields["auto_enable_plugins"]["default"] is True
    unlocked = next(item for item in manifest.capabilities if item.action == "unlocked")
    assert (unlocked.object, unlocked.dangerous, unlocked.title) == (
        "repo",
        False,
        "仓库是否解锁",
    )


# ---------------------------------------------------------------- 路由与服务端口


def test_four_prefixes_bound_with_41_routes_and_overlay_service(kernel):
    assert set(kernel["routes"].all_prefixes()) == set(OFFICIAL_PREFIXES)
    for prefix in OFFICIAL_PREFIXES:
        assert kernel["routes"].owner_of(prefix) == PLUGIN_ID

    counts = {
        prefix: len(_router_pairs(kernel["routes"].get(prefix)[0]))
        for prefix in OFFICIAL_PREFIXES
    }
    assert counts == {
        "/api/apps": 16,
        "/api/repositories": 11,
        "/api/transfers": 7,
        "/api/publishing": 7,
    }
    assert sum(counts.values()) == 41

    provider = kernel["services"].get(SERVICE_SERVICE_OVERLAY_SOURCE)
    assert provider is not None
    assert isinstance(provider, ServiceOverlaySourcePort)
    assert provider.augment_specs([]) == []
    assert provider.overlay_signature() == (0, 0.0)


def test_plugin_imports_respect_whitelist_and_sql_isolation():
    pkg_root = PLUGIN_DIR / "py" / "apphub_apps_lib"
    allowed_prefixes = (
        "fastapi",
        "pydantic",
        "apphub.plugin_sdk",
        "apphub.application.shared",
        "apphub_apps_lib",
    )
    bad_imports: list[str] = []
    for path in pkg_root.rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names:
                    continue
                if any(name == p or name.startswith(p + ".") for p in allowed_prefixes):
                    continue
                bad_imports.append(f"{path.relative_to(PLUGIN_DIR)} -> {name}")
    assert bad_imports == [], "插件出现白名单外 import：\n" + "\n".join(bad_imports)

    # 12 表 SQL 只允许出现在存储层与 service_overlay（overlay_signature 查 bindings）。
    table_re = re.compile(
        r"\bFROM\s+(apps|installs|active_installs|sources|source_catalog|source_meta|"
        r"transfers|published|shares|resource_server_settings|bindings|operations)\b",
        re.IGNORECASE,
    )
    violations: list[str] = []
    for path in pkg_root.rglob("*.py"):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        allowed_sql = (
            "sqlite_catalog" in path.parts
            or path.name == "storage.py"
            or path.name == "service_overlay.py"
        )
        if allowed_sql:
            continue
        text = path.read_text(encoding="utf-8")
        if table_re.search(text):
            violations.append(str(path.relative_to(PLUGIN_DIR)))
    assert violations == [], "业务层出现直连 12 表的 SQL：\n" + "\n".join(violations)


# ---------------------------------------------------------------- capability


def test_capabilities_registered_with_correct_dangerous_flags(kernel):
    entries = kernel["capabilities"].list_entries(owner=PLUGIN_ID)
    assert {entry.fqn for entry in entries} == CAPABILITY_FQNS
    assert len(entries) == 21
    assert {entry.fqn for entry in entries if entry.dangerous} == DANGEROUS_FQNS

    # 危险能力无 confirm 必须被 6010 拦截
    with pytest.raises(AppError) as info:
        kernel["capabilities"].invoke(
            "apphub:apphub-apps:app.open", {"app_id": "demo"}, False
        )
    assert info.value.code == CODE_BAD_REQUEST


def test_repo_unlocked_and_capabilities_smoke(kernel):
    caps = kernel["capabilities"]
    initial = caps.invoke("apphub:apphub-apps:repo.unlocked", {}, False)
    assert initial is False and isinstance(initial, bool)

    client = _http_client(kernel)
    put = client.put(
        "/api/repositories/settings",
        json={
            "sources": [
                {
                    "id": "src",
                    "name": "测试源",
                    "url": "http://127.0.0.1:9/ws",
                    "protocol": "appbox",
                    "token": "tok-1234",
                }
            ]
        },
    ).json()
    assert put["code"] == 0
    assert put["data"]["unlocked"] is True
    # 令牌应落到 config/credentials.json（与既有仓库语义一致）
    assert (kernel["tmp"] / "config" / "credentials.json").is_file()

    unlocked = caps.invoke("apphub:apphub-apps:repo.unlocked", {}, False)
    assert unlocked is True

    settings = caps.invoke("apphub:apphub-apps:repo.get-settings", {}, False)
    assert settings["unlocked"] is True
    assert settings["sources"][0]["id"] == "src"

    added = caps.invoke(
        "apphub:apphub-apps:repo.add-item",
        {
            "source_id": "src",
            "app_key": "工具",
            "version": "1",
            "download_url": "http://127.0.0.1:9/demo.zip",
        },
        False,
    )
    assert added
    catalog = caps.invoke("apphub:apphub-apps:repo.list", {}, False)
    assert catalog["unlocked"] is True
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["manual"] is True

    removed = caps.invoke(
        "apphub:apphub-apps:repo.remove-item",
        {"source_id": "src", "app_key": "工具", "version": "1"},
        True,
    )
    assert removed["removed"] is True
    assert caps.invoke("apphub:apphub-apps:repo.list", {}, False)["total"] == 0


# ---------------------------------------------------------------- 部署端口反转


def test_deploy_preview_works_without_service_plugin_and_add_returns_6025(kernel):
    caps = kernel["capabilities"]
    bundle = _make_bundle_dir(kernel["tmp"])
    imported = caps.invoke(
        "apphub:apphub-apps:app.import",
        {
            "path": str(bundle),
            "kind": "reference",
            "name": "Demo",
            "version": "1.0.0",
        },
        False,
    )
    app_id = imported["app"]["id"]
    install_id = imported["install"]["id"]
    assert app_id == "demo"

    listed = caps.invoke("apphub:apphub-apps:app.list", {}, False)
    assert [item["id"] for item in listed["apps"]] == ["demo"]

    # 无服务插件：预览照常（静态合并），加入服务回 6025 且不留半截绑定
    preview = caps.invoke(
        "apphub:apphub-apps:deploy.preview",
        {"app_id": app_id, "install_id": install_id},
        False,
    )
    assert preview["bundle"]["present"] is True
    assert preview["services"][0]["service_id"] == "app-demo-api"
    assert preview["services"][0]["status"] == "available"

    with pytest.raises(AppError) as info:
        caps.invoke(
            "apphub:apphub-apps:deploy.add",
            {"app_id": app_id, "install_id": install_id, "service_ids": ["api"]},
            False,
        )
    assert info.value.code == CODE_PLUGIN_NOT_ENABLED
    assert _sql_query(kernel["db_path"], "SELECT * FROM bindings") == []

    # 注册 fake 服务控制端口后：add 调 reload_from_overlay 并写 bindings；
    # remove 先 stop 再 reload（顺序正确）。
    control = _FakeServiceControl()
    kernel["services"].register(SERVICE_SERVICE_CONTROL, control, "apphub-services")

    added = caps.invoke(
        "apphub:apphub-apps:deploy.add",
        {"app_id": app_id, "install_id": install_id, "service_ids": ["api"]},
        False,
    )
    assert added["added"] == ["app-demo-api"]
    assert control.calls == [("reload_from_overlay",)]
    rows = _sql_query(kernel["db_path"], "SELECT service_id FROM bindings")
    assert [row[0] for row in rows] == ["app-demo-api"]

    provider = kernel["services"].get(SERVICE_SERVICE_OVERLAY_SOURCE)
    assert provider.overlay_signature()[0] == 1
    merged = provider.augment_specs([])
    assert [spec.id for spec in merged] == ["app-demo-api"]
    assert merged[0].managed_by_app == "demo"

    control.calls.clear()
    removed = caps.invoke(
        "apphub:apphub-apps:deploy.remove",
        {
            "app_id": app_id,
            "install_id": install_id,
            "bundle_service_id": "api",
        },
        True,
    )
    assert removed == {"removed": True, "stopped": True}
    assert control.calls == [("stop", "app-demo-api"), ("reload_from_overlay",)]
    assert _sql_query(kernel["db_path"], "SELECT * FROM bindings") == []
    assert provider.overlay_signature()[0] == 0


# ---------------------------------------------------------------- 阶段回调与释放


def test_phases_reconcile_daemon_and_idempotent_dispose(kernel, monkeypatch):
    # reconcile：写入一条未完成的卸载操作，阶段回调应把它续跑成 done。
    conn = sqlite3.connect(str(kernel["db_path"]))
    conn.execute(
        "INSERT INTO operations(id, kind, state, payload_json, error, created_at, updated_at) "
        "VALUES (?, 'uninstall', 'cleaning', ?, '', 1, 1)",
        (
            "op-recover",
            '{"app_id":"demo","install_id":"missing-inst","stop_services":true,'
            '"remove_files":true,"remove_user_data":false}',
        ),
    )
    conn.commit()
    conn.close()

    reconcile = kernel["registry"].phase_callbacks("reconcile")
    assert [item.owner for item in reconcile] == [PLUGIN_ID]
    reconcile[0].callback()
    state = _sql_query(
        kernel["db_path"], "SELECT state FROM operations WHERE id = 'op-recover'"
    )
    assert state == [("done",)]

    # daemon：启动 transfer 与 publishing（spy 真实 start 并记录顺序）。
    module = kernel["module"]
    calls: list[str] = []
    orig_transfer_start = module.TransferService.start
    orig_publishing_start = module.PublishingService.start

    def transfer_start(self):
        calls.append("transfer")
        return orig_transfer_start(self)

    def publishing_start(self):
        calls.append("publishing")
        return orig_publishing_start(self)

    monkeypatch.setattr(module.TransferService, "start", transfer_start)
    monkeypatch.setattr(module.PublishingService, "start", publishing_start)
    daemon = kernel["registry"].phase_callbacks("daemon")
    assert [item.owner for item in daemon] == [PLUGIN_ID]
    daemon[0].callback()
    assert calls == ["transfer", "publishing"]

    # dispose：关 SQLite、解绑路由/服务/能力，且重复调用幂等。
    closed: list[bool] = []
    orig_close = module.SqliteStore.close

    def spy_close(self):
        closed.append(True)
        return orig_close(self)

    monkeypatch.setattr(module.SqliteStore, "close", spy_close)
    kernel["registry"].dispose_owner(PLUGIN_ID, plugin_dispose=kernel["dispose"])
    assert closed == [True]
    kernel["dispose"]()
    assert closed == [True]

    assert kernel["routes"].all_prefixes() == {}
    assert kernel["services"].get(SERVICE_SERVICE_OVERLAY_SOURCE) is None
    assert kernel["capabilities"].list_entries(owner=PLUGIN_ID) == []

    # 数据库文件落在 data_root 下（不是 config/ 或插件包内）
    assert kernel["db_path"].is_file()
    assert not (kernel["tmp"] / "config" / "apphub.sqlite3").exists()
