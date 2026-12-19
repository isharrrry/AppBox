"""笔记插件后端集成测试：真实内核对象 + 真实 ModuleLoader + 插件 router。

不依赖 `PluginRuntime`（另一并行任务负责），但用的都是宿主真实组件：
`OwnerRegistry` / `RouteRegistry` / `ServiceRegistry` / `CapabilityRegistry` /
`SlotRegistry` / `EventBus` / `SettingsHub` / `PluginContext` / `ModuleLoader`。
"""

from __future__ import annotations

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
from apphub.plugin_sdk import AppError, envelope

PLUGIN_ID = "apphub-notes"
PLUGIN_DIR = Path(__file__).resolve().parents[4] / "plugins" / PLUGIN_ID
PY_ENTRY = "py/apphub_notes_lib/plugin.py"


class _MinimalHost:
    """PluginContext 依赖的最小 host 面（字段与 `plugin_runtime` 对齐）。"""

    def __init__(self, *, host_paths, registry, settings_hub, event_bus) -> None:
        self.host_paths = dict(host_paths)
        self.registry = registry
        self.settings_hub = settings_hub
        self.event_bus = event_bus
        self.platform_facade = None

    def official_prefixes(self, plugin_id: str) -> tuple[str, ...]:
        return ("/api/notes",) if plugin_id == PLUGIN_ID else ()


def _build_app(router) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = 6001 if exc.status_code == 404 else 6010
        return JSONResponse(envelope(code, f"HTTP {exc.status_code}：{exc.detail}"))

    app.include_router(router, prefix="/api/notes")
    return app


@pytest.fixture()
def kernel(tmp_path):
    """真实内核对象 + 加载并 register 后的上下文/路由。"""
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
        tmp_path / "plugin-data",
        Credentials(tmp_path / "credentials.json"),
    )
    # 按真实运行期做法：manifest 里的 settings schema 先登记，默认值由 Hub 补齐。
    manifest = load_manifest_file(
        PLUGIN_DIR / "manifest.json",
        dir_name=f"{PLUGIN_ID}@1.0.0",
        check_entry_files=False,
    )
    tab = manifest.contributes["settingsTabs"][0]
    settings_hub.register_schema(PLUGIN_ID, tab.schema)

    host_paths = {
        "config_dir": str(tmp_path / "config"),
        "data_dir": str(tmp_path / "data"),
        "app_root": str(tmp_path),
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
    try:
        assert module.register(ctx) is None
        yield {
            "ctx": ctx,
            "activation": activation,
            "registry": registry,
            "routes": routes,
            "settings_hub": settings_hub,
            "host_paths": host_paths,
            "manifest": manifest,
        }
    finally:
        registry.dispose_owner(PLUGIN_ID)
        loader.unload(PLUGIN_ID)


def test_manifest_contributes_and_schemas():
    manifest = load_manifest_file(
        PLUGIN_DIR / "manifest.json",
        dir_name=f"{PLUGIN_ID}@1.0.0",
        check_entry_files=False,
    )
    assert manifest.id == PLUGIN_ID
    assert manifest.name == "笔记"
    assert manifest.version == "1.0.0"
    assert manifest.api_version == "1"
    assert manifest.activation == "startup"
    assert manifest.permissions == ("fs.host-write",)
    assert manifest.entries == {
        "python": "py/apphub_notes_lib/plugin.py",
        "web": "web/index.mjs",
    }
    assert [item.path for item in manifest.contributes["nav"]] == ["/notes"]
    assert manifest.contributes["nav"][0].label == "笔记"
    assert manifest.contributes["routes"][0].path == "/notes"
    assert manifest.contributes["routes"][0].component_export == "default"
    tab = manifest.contributes["settingsTabs"][0]
    assert tab.id == PLUGIN_ID
    assert tab.component_export == "Settings"
    fields = tab.schema["fields"]
    assert fields["max_file_mb"]["default"] == 20
    assert fields["max_file_mb"]["min"] == 1 and fields["max_file_mb"]["max"] == 50
    assert fields["default_view"]["options"] == ["list", "split"]
    assert fields["font_scale"]["default"] == 1


def test_register_binds_route_prefix_with_owner(kernel):
    routes = kernel["routes"]
    entry = routes.get("/api/notes")
    assert entry is not None, "register(ctx) 必须绑定 /api/notes 官方槽前缀"
    router, owner = entry
    assert owner == PLUGIN_ID
    assert routes.owner_of("/api/notes") == PLUGIN_ID
    assert router is not None


def test_full_note_lifecycle_and_settings_limit(kernel):
    routes = kernel["routes"]
    ctx = kernel["ctx"]
    router, _owner = routes.get("/api/notes")
    client = TestClient(_build_app(router))

    # 创建 → 保存 → 加附件 → 读 → 删
    created = client.post("/api/notes/", json={"title": "集成测试笔记"}).json()
    assert created["code"] == 0, created
    note_id = created["data"]["note"]["id"]

    saved = client.put(
        f"/api/notes/{note_id}",
        json={"title": "改过的标题", "content": "# 标题\n\n正文\n"},
    ).json()
    assert saved["code"] == 0
    assert saved["data"]["note"]["content"] == "# 标题\n\n正文\n"

    uploaded = client.post(
        f"/api/notes/{note_id}/files",
        content=b"\x89PNG\r\n\x1a\nfake",
        headers={"X-Filename": "shot.png"},
    ).json()
    assert uploaded["code"] == 0, uploaded
    file_name = uploaded["data"]["file"]["name"]

    got = client.get(f"/api/notes/{note_id}").json()
    assert got["code"] == 0
    assert got["data"]["note"]["title"] == "改过的标题"
    assert [item["name"] for item in got["data"]["note"]["files"]] == [file_name]

    downloaded = client.get(f"/api/notes/{note_id}/files/{file_name}")
    assert downloaded.status_code == 200
    assert downloaded.content == b"\x89PNG\r\n\x1a\nfake"
    assert downloaded.headers["x-content-type-options"] == "nosniff"

    removed = client.delete(f"/api/notes/{note_id}").json()
    assert removed["code"] == 0
    assert removed["data"]["files_removed"] == 1
    assert client.get(f"/api/notes/{note_id}").json()["code"] == 6001

    # 数据目录确实在 config/notes/ 下
    notes_root = Path(kernel["host_paths"]["config_dir"]) / "notes"
    assert notes_root.is_dir()

    # 改插件设置后，附件上限立即生效（1 MB）
    saved_settings = ctx.save_settings({"max_file_mb": 1})
    assert saved_settings["max_file_mb"] == 1
    big_note_id = client.post("/api/notes/", json={"title": "大附件"}).json()["data"]["note"]["id"]
    oversized = client.post(
        f"/api/notes/{big_note_id}/files",
        content=b"x" * (1024 * 1024 + 1),
        headers={"X-Filename": "big.bin"},
    ).json()
    assert oversized["code"] == 6010
    assert "太大" in oversized["message"]

    # 解绑后槽前缀消失
    kernel["registry"].dispose_owner(PLUGIN_ID)
    assert routes.get("/api/notes") is None
    assert routes.owner_of("/api/notes") == ""


def test_disposed_context_rejects_writes_with_6029(kernel):
    ctx = kernel["ctx"]
    activation = kernel["activation"]
    router, _owner = kernel["routes"].get("/api/notes")

    activation.valid = False

    for action in (
        lambda: ctx.save_settings({"max_file_mb": 2}),
        lambda: ctx.log("info", "迟到的日志"),
        lambda: ctx.register_router(router, prefix="/api/notes"),
    ):
        with pytest.raises(AppError) as excinfo:
            action()
        assert excinfo.value.code == 6029

    # 即使旧 router 还在某处被引用，经 provider 读设置时也会因 ctx 失效被拒。
    client = TestClient(_build_app(router))
    note_id = "0123456789ab"
    response = client.post(
        f"/api/notes/{note_id}/files",
        content=b"x",
        headers={"X-Filename": "a.txt"},
    ).json()
    assert response["code"] == 6029
