"""通用架子（bare）、standard、安全模式与现场 ops 保底（验收 E1/E2/E4/E6/E7 的启动口径）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apphub.host.settings import Settings
from apphub.host.shell_app import build_shell_runtime
from apphub.testing.plugin_fixtures import stage_official_packages


@pytest.fixture(autouse=True)
def _no_watchdog(monkeypatch):
    monkeypatch.setenv("APPHUB_WATCHDOG", "0")
    monkeypatch.setenv("APPHUB_TICK_S", "3600")


def _make(tmp_path, *, profile="bare", safe_mode=False, packages=None, packages_dirs=None):
    packages_dir = packages or stage_official_packages(tmp_path / "packages")
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return build_shell_runtime(
        data_root=tmp_path / "data",
        config_dir=config_dir,
        repo_root=tmp_path,
        packages_dir=packages_dir,
        profile=profile,
        safe_mode=safe_mode,
        start_mcp=False,
        mount_web=False,
    )


def test_e1_bare_empty_runtime_returns_6025_without_redirect(tmp_path):
    rt = _make(tmp_path, profile="bare")
    try:
        assert rt.plugin_runtime.list_plugins() == []
        assert list((tmp_path / "data" / "plugins").glob("*")) == [] if (tmp_path / "data" / "plugins").exists() else True
        with TestClient(rt.app) as client:
            health = client.get("/api/health").json()["data"]
            assert health["status"] == "ok"
            assert "plugins_revision" in health
            assert health["profile"] == "bare"
            assert health["watchdog"] == {"running": False, "interval_s": 0}
            for path in ("/api/services", "/api/apps", "/api/events", "/api/notes", "/api/resource"):
                resp = client.get(path, follow_redirects=False)
                assert resp.status_code == 200, path
                assert resp.json()["code"] == 6025, path
            payload = client.get("/api/plugins").json()["data"]
            assert payload["profile"] == "bare"
            assert payload["plugins"] == []
            assert payload["root_claimed"] is False
            # packages/ 里的官方包可作为「一键安装」候选返回
            available = client.get("/api/plugins/available").json()["data"]
            assert len(available) == 6
    finally:
        rt.shutdown()


def test_e2_install_apps_plugin_without_restart(tmp_path):
    rt = _make(tmp_path, profile="bare")
    try:
        package_dir = tmp_path / "packages" / "apphub-apps@1.0.0"
        with TestClient(rt.app) as client:
            assert client.get("/api/apps", follow_redirects=False).json()["code"] == 6025
            installed = client.post(
                "/api/plugins/install",
                json={"dir_path": str(package_dir), "enable": True},
            ).json()
            assert installed["code"] == 0, installed
            assert rt.plugin_runtime.plugin_state("apphub-apps") == "active"
            # 无需重启：路由立刻可用；仓库未解锁仍回 6017
            assert client.get("/api/apps", follow_redirects=False).json()["code"] == 0
            assert client.get("/api/repositories").json()["code"] == 6017
            payload = client.get("/api/plugins").json()["data"]
            plugin = next(item for item in payload["plugins"] if item["id"] == "apphub-apps")
            navs = {nav["path"]: nav["visible"] for nav in plugin["contributes"]["nav"]}
            assert navs["/apps"] is True
            assert navs["/repositories"] is False
            assert [tab["id"] for tab in plugin["contributes"]["settingsTabs"]] == ["apphub-apps"]
    finally:
        rt.shutdown()


def test_e4_standard_starts_six_official_plugins(tmp_path):
    rt = _make(tmp_path, profile="standard")
    try:
        statuses = {p["id"]: p["status"] for p in rt.plugin_runtime.list_plugins()}
        assert statuses == {pid: "active" for pid in statuses}
        assert len(statuses) == 6
        with TestClient(rt.app) as client:
            health = client.get("/api/health").json()["data"]
            assert health["profile"] == "standard"
            assert set(health["watchdog"]) == {"running", "interval_s"}
            plugin_tabs = [
                tab
                for p in client.get("/api/plugins").json()["data"]["plugins"]
                for tab in p["contributes"]["settingsTabs"]
            ]
            # 固定 2 Tab（general + plugin-manager）+ 6 个插件各 1 个 = 8
            assert len(plugin_tabs) + 2 == 8
            for path in ("/api/services", "/api/notes", "/api/resource", "/api/events", "/api/apps"):
                assert client.get(path, follow_redirects=False).json()["code"] == 0
    finally:
        rt.shutdown()


def test_e6_safe_mode_skips_all_plugin_python(tmp_path):
    rt = _make(tmp_path, profile="standard", safe_mode=True)
    try:
        plugins = rt.plugin_runtime.list_plugins()
        assert rt.plugin_runtime.is_safe_mode is True
        assert all(p["status"] in ("safe_mode_skipped", "disabled") for p in plugins)
        assert all(p["status"] != "active" for p in plugins)
        with TestClient(rt.app) as client:
            assert client.get("/api/health").json()["data"]["safe_mode"] is True
            assert client.get("/api/services", follow_redirects=False).json()["code"] == 6025
            # 安全模式下仍可禁用坏插件（救砖），壳设置页可用
            assert client.get("/api/plugins").json()["data"]["safe_mode"] is True
            disabled = client.post("/api/plugins/apphub-services/disable").json()
            assert disabled["code"] == 0
    finally:
        rt.shutdown()


def test_settings_from_env_reads_profile_and_safe_mode(monkeypatch):
    monkeypatch.setenv("APPHUB_PROFILE", "ops")
    monkeypatch.setenv("APPHUB_SAFE_MODE", "1")
    settings = Settings.from_env()
    assert settings.profile == "ops"
    assert settings.safe_mode is True
    monkeypatch.delenv("APPHUB_SAFE_MODE")
    assert Settings.from_env().safe_mode is False
    # start.bat / start.sh 必须透传命令行参数（--safe-mode 才能到达 main）
    root = Path(__file__).resolve().parents[4]
    assert "%*" in (root / "start.bat").read_text(encoding="utf-8", errors="ignore")
    assert '"$@"' in (root / "start.sh").read_text(encoding="utf-8", errors="ignore")


def test_e7_ops_profile_restores_services_plugin(tmp_path):
    packages = stage_official_packages(tmp_path / "packages")
    data_dir = tmp_path / "data"
    (data_dir / "plugins").mkdir(parents=True)
    (data_dir / "plugins-state.json").write_text(
        json.dumps(
            {
                "profile": "ops",
                "plugins": {
                    "apphub-services": {
                        "enabled": False,
                        "consent_digest": None,
                        "pinned": False,
                        "origin": "seed",
                        "install_refs": [],
                    }
                },
                "preferred_providers": {},
                "route_overrides": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rt = build_shell_runtime(
        data_root=data_dir,
        config_dir=tmp_path / "config",
        repo_root=tmp_path,
        packages_dir=packages,
        profile=None,  # 从 plugins-state.json 读 ops
        start_mcp=False,
        mount_web=False,
    )
    try:
        assert rt.plugin_runtime.profile == "ops"
        assert rt.plugin_runtime.state_store.get()["plugins"]["apphub-services"]["enabled"] is True
        assert rt.plugin_runtime.plugin_state("apphub-services") == "active"
        with TestClient(rt.app) as client:
            body = client.post("/api/services/nonexistent/start", json={}, follow_redirects=False)
            assert body.status_code == 200  # 无尾斜杠不 307；业务错误仍是 envelope
            assert set(body.json()) == {"code", "message", "data", "trace_id"}
    finally:
        rt.shutdown()

    # 清空插件库后以 ops 重启：自动 seed 并启用 apphub-services
    import shutil

    shutil.rmtree(data_dir / "plugins")
    (data_dir / "plugins-state.json").unlink()
    rt2 = build_shell_runtime(
        data_root=data_dir,
        config_dir=tmp_path / "config",
        repo_root=tmp_path,
        packages_dir=packages,
        profile="ops",
        start_mcp=False,
        mount_web=False,
    )
    try:
        assert rt2.plugin_runtime.state_store.get()["plugins"]["apphub-services"]["enabled"] is True
        assert rt2.plugin_runtime.plugin_state("apphub-services") == "active"
    finally:
        rt2.shutdown()
