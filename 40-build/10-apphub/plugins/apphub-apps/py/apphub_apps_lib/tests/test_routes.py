"""4 个官方槽前缀的 50 条路由快照对账（§4.6）+ 最小 envelope 冒烟。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from apphub.plugin_sdk import AppError, envelope
from apphub_apps_lib.apps.usecase import AppService
from apphub_apps_lib.deployments.usecase import DeploymentService
from apphub_apps_lib.http import (
    build_apps_router,
    build_publishing_router,
    build_repositories_router,
    build_transfers_router,
)
from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.credentials import Credentials
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.publishing.usecase import PublishingService
from apphub_apps_lib.repositories.usecase import RepositoryService
from apphub_apps_lib.transfers.usecase import TransferService

APPS_EXPECTED = {
    ("GET", "/"),
    ("POST", "/import"),
    ("POST", "/upload"),
    ("POST", "/import-appbox/preview"),
    ("POST", "/import-appbox"),
    ("GET", "/{app_id}"),
    ("GET", "/{app_id}/installs/{install_id}/icon"),
    ("POST", "/{app_id}/open"),
    ("POST", "/{app_id}/copy-package"),
    ("POST", "/{app_id}/versions/{install_id}/activate"),
    ("PATCH", "/{app_id}"),
    ("GET", "/{app_id}/versions/{install_id}/deployments"),
    ("POST", "/{app_id}/versions/{install_id}/deployments"),
    ("DELETE", "/{app_id}/versions/{install_id}/deployments/{bundle_service_id}"),
    ("GET", "/{app_id}/versions/{install_id}/uninstall-preview"),
    ("POST", "/{app_id}/versions/{install_id}/uninstall"),
}

REPOSITORIES_EXPECTED = {
    ("GET", "/settings"),
    ("PUT", "/settings"),
    ("GET", "/"),
    ("GET", "/icon"),
    ("POST", "/items"),
    ("POST", "/items/remove"),
    ("POST", "/refresh"),
    ("POST", "/config/export"),
    ("POST", "/config/preview"),
    ("POST", "/config/import"),
    ("POST", "/config/restore"),
    ("GET", "/dingtalk/accounts"),
    ("PUT", "/dingtalk/settings"),
    ("POST", "/dingtalk/accounts/login"),
    ("GET", "/dingtalk/accounts/login/{session_id}"),
    ("POST", "/dingtalk/accounts/login/{session_id}/cancel"),
    ("GET", "/dingtalk/accounts/{account_id}/spaces"),
    ("GET", "/dingtalk/accounts/{account_id}/folders"),
    ("POST", "/dingtalk/accounts/{account_id}/spaces/add"),
    ("DELETE", "/dingtalk/accounts/{account_id}"),
}

TRANSFERS_EXPECTED = {
    ("GET", "/"),
    ("POST", "/download"),
    ("POST", "/{task_id}/pause"),
    ("POST", "/{task_id}/resume"),
    ("POST", "/{task_id}/cancel"),
    ("POST", "/{task_id}/cleanup"),
    ("POST", "/clear"),
}

PUBLISHING_EXPECTED = {
    ("GET", "/"),
    ("PUT", "/settings"),
    ("POST", "/items"),
    ("DELETE", "/items/{item_id}"),
    ("POST", "/shares"),
    ("DELETE", "/shares/{share_id}"),
    ("POST", "/push"),
}


def _pairs(router) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or ():
            if method in ("HEAD", "OPTIONS"):
                continue
            pairs.add((method, route.path))
    return pairs


def _build(tmp_path: Path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    credentials = Credentials(tmp_path / "config" / "credentials.json")
    apps = AppService(store, paths)
    repositories = RepositoryService(store, credentials, paths)
    transfers = TransferService(store, paths, apps, repositories)
    publishing = PublishingService(store, paths, credentials)
    deployments = DeploymentService(store, paths, reload_config=lambda: None)
    routers = {
        "/api/apps": build_apps_router(apps, paths, deployments),
        "/api/repositories": build_repositories_router(repositories),
        "/api/transfers": build_transfers_router(transfers),
        "/api/publishing": build_publishing_router(publishing),
    }
    return store, routers


def test_route_counts_match_contract_16_20_7_7(tmp_path):
    store, routers = _build(tmp_path)
    try:
        apps_router = routers["/api/apps"]
        repos_router = routers["/api/repositories"]
        transfers_router = routers["/api/transfers"]
        publishing_router = routers["/api/publishing"]

        assert _pairs(apps_router) == APPS_EXPECTED
        assert _pairs(repos_router) == REPOSITORIES_EXPECTED
        assert _pairs(transfers_router) == TRANSFERS_EXPECTED
        assert _pairs(publishing_router) == PUBLISHING_EXPECTED

        assert len(_pairs(apps_router)) == 16
        assert len(_pairs(repos_router)) == 20
        assert len(_pairs(transfers_router)) == 7
        assert len(_pairs(publishing_router)) == 7
        assert (
            len(_pairs(apps_router))
            + len(_pairs(repos_router))
            + len(_pairs(transfers_router))
            + len(_pairs(publishing_router))
        ) == 50
    finally:
        store.close()


def test_apps_static_routes_registered_before_app_id(tmp_path):
    """静态路径必须先于 `/{app_id}` 注册，否则会被路径参数抢先匹配。"""
    store, routers = _build(tmp_path)
    try:
        paths = [
            route.path
            for route in routers["/api/apps"].routes
            if isinstance(route, APIRoute)
        ]
        app_id_index = paths.index("/{app_id}")
        for static_path in ("/import", "/upload", "/import-appbox/preview", "/import-appbox"):
            assert paths.index(static_path) < app_id_index, static_path
    finally:
        store.close()


def test_envelope_smoke_for_apps_and_repositories(tmp_path):
    store, routers = _build(tmp_path)
    try:
        app = FastAPI()

        @app.exception_handler(AppError)
        async def on_app_error(_request, exc: AppError):
            return JSONResponse(envelope(exc.code, exc.message))

        for prefix, router in routers.items():
            app.include_router(router, prefix=prefix)
        client = TestClient(app)

        apps_body = client.get("/api/apps").json()
        assert set(apps_body) == {"code", "message", "data", "trace_id"}
        assert apps_body["code"] == 0
        assert apps_body["data"] == {"apps": [], "categories": []}

        # 仓库未解锁：列表回 6017 的统一 envelope；设置端点正常回 0。
        locked_body = client.get("/api/repositories").json()
        assert set(locked_body) == {"code", "message", "data", "trace_id"}
        assert locked_body["code"] == 6017

        settings_body = client.get("/api/repositories/settings").json()
        assert set(settings_body) == {"code", "message", "data", "trace_id"}
        assert settings_body["code"] == 0
        assert settings_body["data"]["unlocked"] is False
    finally:
        store.close()
