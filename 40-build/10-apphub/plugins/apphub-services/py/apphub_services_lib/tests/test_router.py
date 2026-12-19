"""§4.6 路由对账：7 个前缀、26 条 (method, path) 与 FastAPI 快速冒烟。

只依赖插件自身与 `apphub.plugin_sdk`（不引入宿主 pluginhost / testing 模块）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope

from apphub_services_lib.http.services_routes import build_service_routers
from apphub_services_lib.outbound.memory_store import MemoryStore
from apphub_services_lib.scheduler.loop import WatchdogLoop
from apphub_services_lib.services.config import load_config
from apphub_services_lib.services.service_store import ServiceStore
from apphub_services_lib.supervisor.usecase import Supervisor
from apphub_services_lib.tests.fakes import FakeClock, FakePorts, FakeProcesses

BASELINE = """\
tick_interval_s: 3
services:
  - id: demo
    label: 演示条目
    group: 演示
    default_mode: run
    watchdog: false
    modes:
      run:
        label: 直接启动
        cmd: echo hi
        ports: [5085]
"""

# §4.6 的 26 条路由（按前缀分组，路径为该前缀 router 内的相对路径）。
EXPECTED: dict[str, set[tuple[str, str]]] = {
    "/api/services": {
        ("GET", "/"),
        ("GET", "/{service_id}"),
        ("GET", "/{service_id}/log"),
        ("POST", "/{service_id}/start"),
        ("POST", "/{service_id}/stop"),
        ("POST", "/{service_id}/restart"),
        ("POST", "/{service_id}/mode"),
        ("POST", "/{service_id}/focus"),
        ("GET", "/{service_id}/icon"),
        ("POST", "/{service_id}/watchdog"),
    },
    "/api/ports": {
        ("GET", "/"),
        ("POST", "/kill"),
    },
    "/api/groups": {
        ("POST", "/{action}"),
    },
    "/api/tick": {
        ("POST", "/"),
    },
    "/api/config": {
        ("GET", "/"),
    },
    "/api/admin/services": {
        ("GET", "/"),
        ("POST", "/"),
        ("PUT", "/{service_id}"),
        ("DELETE", "/{service_id}"),
        ("GET", "/export"),
        ("POST", "/import"),
        ("POST", "/{service_id}/legend"),
        ("DELETE", "/{service_id}/legend/{index}"),
        ("POST", "/detect"),
        ("POST", "/pick"),
    },
    "/api/legends": {
        ("GET", "/{service_id}/{filename}"),
    },
}


@pytest.fixture()
def stack(tmp_path: Path):
    baseline = tmp_path / "services.yaml"
    local = tmp_path / "services.local.yaml"
    baseline.write_text(BASELINE, encoding="utf-8")
    config = load_config(baseline, repo_root=tmp_path, local_path=local)
    clock = FakeClock()
    store = MemoryStore(clock=clock)
    for spec in config.services:
        store.update(spec.id, watchdog=spec.watchdog, mode=spec.default_mode)
    processes = FakeProcesses()
    ports = FakePorts()
    supervisor = Supervisor(
        config=config,
        processes=processes,
        ports=ports,
        store=store,
        clock=clock,
    )
    watchdog = WatchdogLoop(supervisor=supervisor, interval_s=3)
    service_store = ServiceStore(baseline, local)
    routers = build_service_routers(
        supervisor,
        watchdog,
        service_store,
        tmp_path,
        None,
        icon_for_cmd=None,
        pick_path=None,
        store=store,
    )
    return {
        "routers": routers,
        "supervisor": supervisor,
        "watchdog": watchdog,
        "store": store,
        "service_store": service_store,
    }


def _routes_of(router) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in router.routes:
        path = getattr(route, "path", "")
        for method in getattr(route, "methods", None) or ():
            # 不把 FastAPI/Starlette 的自动方法算进契约（这里 APIRoute 只给显式方法）
            out.add((str(method).upper(), path))
    return out


def test_seven_prefix_routers_match_section_4_6(stack):
    routers = stack["routers"]
    assert list(routers) == list(EXPECTED)
    assert len(routers) == 7

    total = 0
    for prefix, expected_routes in EXPECTED.items():
        actual = _routes_of(routers[prefix])
        assert actual == expected_routes, f"{prefix} 路由对不上：{sorted(actual ^ expected_routes)}"
        total += len(actual)
    assert total == 26


def test_static_admin_paths_are_registered_before_parameterized_routes(stack):
    """`/export`、`/import`、`/detect`、`/pick` 必须先于 `/{service_id}` 注册，避免被参数路由吃掉。"""
    paths = [route.path for route in stack["routers"]["/api/admin/services"].routes]
    for static_path in ("/export", "/import", "/detect", "/pick"):
        assert paths.index(static_path) < paths.index("/{service_id}")


def _client(stack) -> TestClient:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    for prefix, router in stack["routers"].items():
        app.include_router(router, prefix=prefix)
    return TestClient(app)


def test_catalog_config_and_tick_endpoints_roundtrip(stack):
    client = _client(stack)

    catalog = client.get("/api/services/").json()
    assert catalog["code"] == 0
    assert [item["id"] for item in catalog["data"]["services"]] == ["demo"]
    assert catalog["data"]["services"][0]["status"] == "stopped"

    single = client.get("/api/services/demo").json()
    assert single["code"] == 0
    assert single["data"]["id"] == "demo"

    config = client.get("/api/config/").json()
    assert config["code"] == 0
    assert config["data"]["tick_interval_s"] == 3.0
    assert str(config["data"]["repo_root"])

    tick = client.post("/api/tick/").json()
    assert tick["code"] == 0
    assert tick["data"]["busy"] is False

    ports = client.get("/api/ports/").json()
    assert ports["code"] == 0
    assert ports["data"]["ports"] == []

    log = client.get("/api/services/demo/log?lines=1").json()
    assert log["code"] == 0
    assert log["data"]["path"].endswith("demo.log")

    admin = client.get("/api/admin/services/").json()
    assert admin["code"] == 0
    assert [item["id"] for item in admin["data"]["services"]] == ["demo"]


def test_lines_are_clamped_to_10_5000(tmp_path: Path):
    seen: dict[str, int] = {}

    class _RecordingSupervisor:
        def tail(self, service_id, *, lines=200):
            seen["lines"] = lines
            return {"service_id": service_id, "path": "", "text": ""}

        def catalog(self):
            return {"repo_root": str(tmp_path), "tick_interval_s": 3.0, "warnings": [], "services": [], "ports": []}

    routers = build_service_routers(
        _RecordingSupervisor(), None, None, tmp_path, None, None, None, MemoryStore()
    )
    app = FastAPI()
    app.include_router(routers["/api/services"], prefix="/api/services")
    client = TestClient(app)
    client.get("/api/services/demo/log?lines=99999")
    assert seen["lines"] == 5000
    client.get("/api/services/demo/log?lines=1")
    assert seen["lines"] == 10


def test_icon_route_uses_icon_for_cmd_callback_and_errors_with_6001_when_empty(tmp_path: Path):
    class _IconSupervisor:
        def __init__(self, data):
            self._data = data

        def icon_target(self, service_id):
            return "python x.py", ""

    _write_baseline(tmp_path)
    service_store = ServiceStore(tmp_path / "services.yaml", tmp_path / "services.local.yaml")

    # 有图标：返回 image/png 二进制
    app = FastAPI()
    app.include_router(
        build_service_routers(
            _IconSupervisor(b"PNG"),
            None,
            service_store,
            tmp_path,
            None,
            icon_for_cmd=lambda cmd, cwd="": b"PNG",
            pick_path=None,
            store=MemoryStore(),
        )["/api/services"],
        prefix="/api/services",
    )
    response = TestClient(app).get("/api/services/demo/icon")
    assert response.status_code == 200
    assert response.content == b"PNG"
    assert response.headers["content-type"] == "image/png"

    # 回调没有结果：回 6001（不是 500）
    app2 = FastAPI()

    @app2.exception_handler(AppError)
    async def _on_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(envelope(exc.code, exc.message))

    app2.include_router(
        build_service_routers(
            _IconSupervisor(None),
            None,
            service_store,
            tmp_path,
            None,
            icon_for_cmd=lambda cmd, cwd="": None,
            pick_path=None,
            store=MemoryStore(),
        )["/api/services"],
        prefix="/api/services",
    )
    body = TestClient(app2).get("/api/services/demo/icon").json()
    assert body["code"] == 6001


def _write_baseline(tmp_path: Path) -> Path:
    path = tmp_path / "services.yaml"
    path.write_text(BASELINE, encoding="utf-8")
    return path
