"""部署控制台路由：预览、加入/解绑、卸载预览/卸载与路由不重复注册。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope
from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.http import build_apps_router
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.deployments.usecase import DeploymentService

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


class FakeSupervisor:
    def __init__(self):
        self.running: set[str] = set()
        self.stopped: list[str] = []

    def services(self):
        return ()

    def service(self, service_id):
        if service_id in self.running:
            return {"id": service_id, "status": "running", "pid": 1234}
        return {"id": service_id, "status": "stopped", "pid": None}

    def stop(self, service_id):
        self.stopped.append(service_id)
        self.running.discard(service_id)
        return {"id": service_id, "status": "stopped", "pid": None}


@pytest.fixture()
def stack(tmp_path):
    store = SqliteStore(tmp_path / "data" / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    app_root = tmp_path / "apps" / "demo"
    (app_root / "bin").mkdir(parents=True)
    (app_root / "bin" / "demo.exe").write_bytes(b"exe")
    (app_root / "config.ini").write_text("original", encoding="utf-8")
    (app_root / "apphub.yaml").write_text(BUNDLE_YAML, encoding="utf-8")
    import json

    from apphub_apps_lib.outbound import package_io

    manifest = json.dumps(
        {
            "files": {
                "bin/demo.exe": package_io.sha256_file(app_root / "bin" / "demo.exe"),
                "config.ini": package_io.sha256_file(app_root / "config.ini"),
                "apphub.yaml": package_io.sha256_file(app_root / "apphub.yaml"),
            }
        }
    )
    store.execute(
        """
        INSERT INTO installs
            (id, app_id, version, name, kind, install_path, entry, category,
             description, manifest_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "inst-1",
            "demo",
            "1.0.0",
            "Demo",
            "managed",
            str(app_root),
            "bin/demo.exe",
            "工具",
            "演示",
            manifest,
            1.0,
            1.0,
        ),
    )
    fake_supervisor = FakeSupervisor()
    reload_calls: list[int] = []
    service = DeploymentService(
        store,
        paths,
        reload_config=lambda: reload_calls.append(1),
        supervisor=fake_supervisor,
    )
    app = FastAPI()

    @app.exception_handler(AppError)
    async def on_app_error(_request, exc: AppError):
        return JSONResponse(envelope(exc.code, exc.message))

    app.include_router(
        build_apps_router(AppService(store, paths), paths, service),
        prefix="/api/apps",
    )
    return TestClient(app), service, app, fake_supervisor, app_root, reload_calls


def test_deployment_routes_are_registered_once(stack):
    _, _, app, *_ = stack
    # 新版 FastAPI 的 include_router 用 `_IncludedRouter` 包装，不会把子路由摊平到
    # app.routes；这里按前缀展开子路由，语义等价于原 create_app 的扁平 paths。
    paths: list[str] = []
    for route in app.routes:
        if getattr(route, "original_router", None) is not None:
            prefix = getattr(getattr(route, "include_context", None), "prefix", "")
            paths.extend(prefix + item.path for item in route.original_router.routes)
        else:
            paths.append(getattr(route, "path", ""))
    assert paths.count("/api/apps/{app_id}/versions/{install_id}/uninstall-preview") == 1
    assert paths.count("/api/apps/{app_id}/versions/{install_id}/uninstall") == 1
    # GET 与 POST 两条路由共用同一路径
    assert paths.count("/api/apps/{app_id}/versions/{install_id}/deployments") == 2


def test_preview_add_remove_via_http(stack):
    client, service, app, fake_supervisor, root, reload_calls = stack
    preview = client.get("/api/apps/demo/versions/inst-1/deployments").json()
    assert preview["code"] == 0
    assert preview["data"]["bundle"]["present"] is True
    assert preview["data"]["services"][0]["service_id"] == "app-demo-api"
    assert preview["data"]["services"][0]["status"] == "available"

    added = client.post(
        "/api/apps/demo/versions/inst-1/deployments",
        json={"service_ids": ["api"]},
    ).json()
    assert added["code"] == 0
    assert added["data"]["added"] == ["app-demo-api"]
    assert added["data"]["conflicts"] == []
    assert reload_calls

    fake_supervisor.running.add("app-demo-api")
    removed = client.request(
        "DELETE",
        "/api/apps/demo/versions/inst-1/deployments/api",
        json={"stop": True},
    ).json()
    assert removed["code"] == 0
    assert removed["data"] == {"removed": True, "stopped": True}
    assert fake_supervisor.stopped == ["app-demo-api"]


def test_uninstall_preview_and_uninstall_via_http(stack):
    client, service, app, fake_supervisor, root, reload_calls = stack
    client.post(
        "/api/apps/demo/versions/inst-1/deployments",
        json={"service_ids": ["api"]},
    )
    (root / "user.db").write_bytes(b"user")
    # 模拟用户改动自带配置：它应作为用户数据保留
    (root / "config.ini").write_text("user changed", encoding="utf-8")
    preview = client.get(
        "/api/apps/demo/versions/inst-1/uninstall-preview"
    ).json()
    assert preview["code"] == 0
    assert preview["data"]["kind"] == "managed"
    assert preview["data"]["files"] == ["apphub.yaml", "bin/demo.exe"]
    assert "user.db" in preview["data"]["kept_user_data"]
    assert "config.ini" in preview["data"]["kept_user_data"]

    result = client.post(
        "/api/apps/demo/versions/inst-1/uninstall",
        json={"remove_user_data": False},
    ).json()
    assert result["code"] == 0
    assert result["data"]["removed_services"] == ["app-demo-api"]
    assert result["data"]["removed_files"] == 2
    assert (root / "user.db").exists()
    assert (root / "config.ini").exists()
    assert not (root / "bin" / "demo.exe").exists()
