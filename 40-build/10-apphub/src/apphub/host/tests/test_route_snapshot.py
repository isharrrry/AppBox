"""94 条既有路由归属快照（计划 §4.6 对账表 + Task 6.3）。

壳普通路由 7 条 + services 26 + resource 3 + notes 8 + apps 50 = 94。
同时验证：禁用某插件后其槽位立即回 HTTP 200 envelope `6025`（无 307）。
"""

from __future__ import annotations

import os

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Match

from apphub.host.shell_app import build_shell_runtime
from apphub.testing.plugin_fixtures import stage_official_packages


def _methods(route: APIRoute) -> set[str]:
    return {method.upper() for method in (route.methods or set()) if method.upper() != "HEAD"}


SHELL_ROUTES = {
    ("GET", "/api/auth/status"),
    ("POST", "/api/auth/login"),
    ("GET", "/api/console/settings"),
    ("PUT", "/api/console/settings"),
    ("GET", "/api/health"),
    ("GET", "/api/icon"),
    ("GET", "/api/events"),
}

SERVICES_ROUTES = {
    ("GET", "/api/services"),
    ("GET", "/api/services/{service_id}"),
    ("GET", "/api/services/{service_id}/log"),
    ("POST", "/api/services/{service_id}/start"),
    ("POST", "/api/services/{service_id}/stop"),
    ("POST", "/api/services/{service_id}/restart"),
    ("POST", "/api/services/{service_id}/mode"),
    ("POST", "/api/services/{service_id}/focus"),
    ("GET", "/api/services/{service_id}/icon"),
    ("POST", "/api/services/{service_id}/watchdog"),
    ("GET", "/api/ports"),
    ("POST", "/api/ports/kill"),
    ("POST", "/api/groups/{action}"),
    ("POST", "/api/tick"),
    ("GET", "/api/config"),
    ("GET", "/api/admin/services"),
    ("POST", "/api/admin/services"),
    ("PUT", "/api/admin/services/{service_id}"),
    ("DELETE", "/api/admin/services/{service_id}"),
    ("GET", "/api/admin/services/export"),
    ("POST", "/api/admin/services/import"),
    ("POST", "/api/admin/services/{service_id}/legend"),
    ("DELETE", "/api/admin/services/{service_id}/legend/{index}"),
    ("POST", "/api/admin/services/detect"),
    ("POST", "/api/admin/services/pick"),
    ("GET", "/api/legends/{service_id}/{filename}"),
}

RESOURCE_ROUTES = {
    ("GET", "/api/resource"),
    ("PUT", "/api/resource/config"),
    ("POST", "/api/resource/report"),
}

NOTES_ROUTES = {
    ("GET", "/api/notes"),
    ("POST", "/api/notes"),
    ("GET", "/api/notes/{note_id}"),
    ("PUT", "/api/notes/{note_id}"),
    ("DELETE", "/api/notes/{note_id}"),
    ("POST", "/api/notes/{note_id}/files"),
    ("GET", "/api/notes/{note_id}/files/{name}"),
    ("DELETE", "/api/notes/{note_id}/files/{name}"),
}

APPS_ROUTES = {
    ("GET", "/api/apps"),
    ("POST", "/api/apps/import"),
    ("POST", "/api/apps/upload"),
    ("POST", "/api/apps/import-appbox/preview"),
    ("POST", "/api/apps/import-appbox"),
    ("GET", "/api/apps/{app_id}"),
    ("GET", "/api/apps/{app_id}/installs/{install_id}/icon"),
    ("POST", "/api/apps/{app_id}/open"),
    ("POST", "/api/apps/{app_id}/copy-package"),
    ("POST", "/api/apps/{app_id}/versions/{install_id}/activate"),
    ("PATCH", "/api/apps/{app_id}"),
    ("GET", "/api/apps/{app_id}/versions/{install_id}/deployments"),
    ("POST", "/api/apps/{app_id}/versions/{install_id}/deployments"),
    ("DELETE", "/api/apps/{app_id}/versions/{install_id}/deployments/{bundle_service_id}"),
    ("GET", "/api/apps/{app_id}/versions/{install_id}/uninstall-preview"),
    ("POST", "/api/apps/{app_id}/versions/{install_id}/uninstall"),
    ("GET", "/api/repositories/settings"),
    ("PUT", "/api/repositories/settings"),
    ("GET", "/api/repositories"),
    ("GET", "/api/repositories/icon"),
    ("POST", "/api/repositories/items"),
    ("POST", "/api/repositories/items/remove"),
    ("POST", "/api/repositories/refresh"),
    ("POST", "/api/repositories/config/export"),
    ("POST", "/api/repositories/config/preview"),
    ("POST", "/api/repositories/config/import"),
    ("POST", "/api/repositories/config/restore"),
    ("GET", "/api/repositories/dingtalk/accounts"),
    ("PUT", "/api/repositories/dingtalk/settings"),
    ("POST", "/api/repositories/dingtalk/accounts/login"),
    ("GET", "/api/repositories/dingtalk/accounts/login/{session_id}"),
    ("POST", "/api/repositories/dingtalk/accounts/login/{session_id}/cancel"),
    ("GET", "/api/repositories/dingtalk/accounts/{account_id}/spaces"),
    ("GET", "/api/repositories/dingtalk/accounts/{account_id}/folders"),
    ("POST", "/api/repositories/dingtalk/accounts/{account_id}/spaces/add"),
    ("DELETE", "/api/repositories/dingtalk/accounts/{account_id}"),
    ("GET", "/api/transfers"),
    ("POST", "/api/transfers/download"),
    ("POST", "/api/transfers/{task_id}/pause"),
    ("POST", "/api/transfers/{task_id}/resume"),
    ("POST", "/api/transfers/{task_id}/cancel"),
    ("POST", "/api/transfers/{task_id}/cleanup"),
    ("POST", "/api/transfers/clear"),
    ("GET", "/api/publishing"),
    ("PUT", "/api/publishing/settings"),
    ("POST", "/api/publishing/items"),
    ("DELETE", "/api/publishing/items/{item_id}"),
    ("POST", "/api/publishing/shares"),
    ("DELETE", "/api/publishing/shares/{share_id}"),
    ("POST", "/api/publishing/push"),
}

EXPECTED_TOTAL = SHELL_ROUTES | SERVICES_ROUTES | RESOURCE_ROUTES | NOTES_ROUTES | APPS_ROUTES


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    # 测试里不起真实看门狗线程
    monkeypatch.setenv("APPHUB_WATCHDOG", "0")
    monkeypatch.setenv("APPHUB_TICK_S", "3600")
    packages = stage_official_packages(tmp_path / "packages")
    config_dir = tmp_path / "config"
    # 不写 services.yaml：服务插件在基线缺失时按空清单启动（不启动任何真实进程）
    rt = build_shell_runtime(
        data_root=tmp_path / "data",
        config_dir=config_dir,
        repo_root=tmp_path,
        packages_dir=packages,
        profile="standard",
        start_mcp=False,
        mount_web=False,
    )
    yield rt
    rt.shutdown()


def _collect_plugin_routes(rt) -> dict[str, set[tuple[str, str]]]:
    result: dict[str, set[tuple[str, str]]] = {}
    for owner, prefixes in {
        "apphub-services": (
            "/api/services",
            "/api/ports",
            "/api/groups",
            "/api/tick",
            "/api/config",
            "/api/admin/services",
            "/api/legends",
        ),
        "apphub-resource": ("/api/resource",),
        "apphub-notes": ("/api/notes",),
        "apphub-apps": ("/api/apps", "/api/repositories", "/api/transfers", "/api/publishing"),
    }.items():
        rows: set[tuple[str, str]] = set()
        for prefix in prefixes:
            router = rt.plugin_runtime.routes.get_official(prefix)
            assert router is not None, f"未绑定前缀 {prefix}"
            for route in router.routes:
                if not isinstance(route, APIRoute):
                    continue
                rel = route.path
                full = prefix if rel in ("", "/") else prefix + rel
                for method in _methods(route):
                    rows.add((method, full))
        result[owner] = rows
    return result


def test_route_snapshot_matches_expected_routes(runtime):
    # 1) 壳普通路由：只挑壳自己的（排除 /api/plugins*、/api/capabilities* 与静态资源）
    shell_rows: set[tuple[str, str]] = set()
    for route in runtime.app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path.startswith(("/api/plugins", "/api/capabilities", "/plugin-assets")):
            continue
        for method in _methods(route):
            shell_rows.add((method, route.path))
    assert shell_rows == SHELL_ROUTES
    assert len(shell_rows) == 7

    by_plugin = _collect_plugin_routes(runtime)
    assert by_plugin["apphub-services"] == SERVICES_ROUTES
    assert len(by_plugin["apphub-services"]) == 26
    assert by_plugin["apphub-resource"] == RESOURCE_ROUTES
    assert len(by_plugin["apphub-resource"]) == 3
    assert by_plugin["apphub-notes"] == NOTES_ROUTES
    assert len(by_plugin["apphub-notes"]) == 8
    assert by_plugin["apphub-apps"] == APPS_ROUTES
    assert len(by_plugin["apphub-apps"]) == 50

    all_rows = shell_rows | set().union(*by_plugin.values())
    assert all_rows == EXPECTED_TOTAL
    assert len(all_rows) == 94


def test_each_slot_route_declares_full_match_without_trailing_slash(runtime):
    """槽位 Route 对精确前缀返回 Match.FULL（Starlette 不会触发 307 重定向）。"""
    slot_routes = [
        route
        for route in runtime.app.router.routes
        if route.__class__.__name__ == "SlotPrefixRoute"
    ]
    assert len(slot_routes) >= 14
    scope = {"type": "http", "path": "/api/services", "method": "GET", "headers": []}
    full = [route for route in slot_routes if route.matches(scope)[0] == Match.FULL]
    assert len(full) == 1
    # 不吞相邻前缀
    scope_ext = {"type": "http", "path": "/api/services-ext", "method": "GET", "headers": []}
    assert all(route.matches(scope_ext)[0] == Match.NONE for route in slot_routes)


def test_disabling_plugin_returns_6025_without_redirect(runtime):
    with TestClient(runtime.app) as client:
        ok = client.get("/api/services", follow_redirects=False)
        assert ok.status_code == 200 and ok.json()["code"] == 0

        disabled = client.post("/api/plugins/apphub-services/disable")
        assert disabled.json()["code"] == 0
        resp = client.get("/api/services", follow_redirects=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 6025
        assert set(body) == {"code", "message", "data", "trace_id"}
        # 其它插件不受影响
        assert client.get("/api/notes", follow_redirects=False).json()["code"] == 0
        # 重新启用立即恢复（无需重启）
        assert client.post("/api/plugins/apphub-services/enable").json()["code"] == 0
        assert client.get("/api/services", follow_redirects=False).json()["code"] == 0


def test_events_facade_6025_when_events_plugin_disabled(runtime):
    with TestClient(runtime.app) as client:
        assert client.get("/api/events").json()["code"] == 0
        assert client.post("/api/plugins/apphub-events/disable").json()["code"] == 0
        resp = client.get("/api/events")
        assert resp.json()["code"] == 6025
        assert "事件日志" in resp.json()["message"]


def test_plugins_payload_has_8_settings_tabs_and_expected_nav(runtime):
    with TestClient(runtime.app) as client:
        payload = client.get("/api/plugins").json()["data"]
    assert payload["profile"] == "standard"
    assert payload["root_claimed"] is True
    tabs = []
    for plugin in payload["plugins"]:
        for tab in plugin["contributes"]["settingsTabs"]:
            tabs.append(tab["id"])
    assert sorted(tabs) == sorted(
        ["apphub-apps", "apphub-events", "apphub-notes", "apphub-resource", "apphub-services", "apphub-theme"]
    )
    navs = []
    for plugin in payload["plugins"]:
        for nav in plugin["contributes"]["nav"]:
            navs.append((nav["path"], nav.get("visible")))
    assert ("/apps", True) in navs
    # 仓库未解锁时 visible=false
    assert ("/repositories", False) in navs or all(path != "/repositories" for path, _ in navs)
