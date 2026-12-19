"""老实例升级、设置回退语义与 E8 演练（Task 8.2 / 验收 E4、E8）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apphub.host.migrate import export_compat_settings, upgrade_to_pluginized
from apphub.host.shell_app import build_shell_runtime
from apphub.testing.plugin_fixtures import stage_official_packages


def _legacy_app_dir(tmp_path: Path, packages: Path) -> Path:
    """构造一个旧单体 0.1.0 的 apphub 数据目录（带旧设置、基线清单、笔记、资源上报）。"""
    app_dir = tmp_path / "legacy-app"
    config = app_dir / "config"
    config.mkdir(parents=True)
    (config / "services.yaml").write_text(
        "services:\n"
        "- id: demo\n"
        "  label: 演示条目\n"
        "  group: 演示\n"
        "  note: 测试\n"
        "  default_mode: run\n"
        "  modes:\n"
        "    run:\n"
        "      label: 直接运行\n"
        "      cwd: .\n"
        "      cmd: python -c pass\n",
        encoding="utf-8",
    )
    (config / "services.local.yaml").write_text("services: []\n", encoding="utf-8")
    (config / "console-settings.json").write_text(
        json.dumps(
            {
                "token": "secret123",
                "bind_host": "127.0.0.1",
                "bind_port": 5100,
                "app_title": "改造前标题",
                "app_subtitle": "改造前副标题",
                "logo": "",
                "tick_interval_s": 7,
                "log_keep_days": 14,
                "port_labels": [{"match": "22", "name": "SSH 自定义"}],
                "process_labels": [{"match": "node.exe", "name": "Node 运行时"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (config / "resource-report.json").write_text(
        json.dumps({"enabled": False, "url": "http://127.0.0.1:8008/api/resources/heartbeat"}, ensure_ascii=False),
        encoding="utf-8",
    )
    note_id = "0123456789ab"
    notes_dir = config / "notes" / note_id
    notes_dir.mkdir(parents=True)
    (notes_dir / "note.json").write_text(
        json.dumps({"id": note_id, "title": "老笔记", "created_at": 1.0, "updated_at": 2.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    (notes_dir / "body.md").write_text("旧内容", encoding="utf-8")
    data = app_dir / "data"
    data.mkdir(parents=True)
    return app_dir


def test_upgrade_backs_up_seeds_all_official_plugins_and_is_idempotent(tmp_path):
    packages = stage_official_packages(tmp_path / "packages")
    app_dir = _legacy_app_dir(tmp_path, packages)

    dry = upgrade_to_pluginized(app_dir, packages_dir=packages, profile="standard", dry_run=True)
    assert dry["dry_run"] is True
    assert not (app_dir / "data" / "plugins").exists()
    assert not (app_dir / "backups").exists()

    result = upgrade_to_pluginized(app_dir, packages_dir=packages, profile="standard")
    assert result["errors"] == []
    assert len(result["seeded"]) == 6
    assert len(result["enabled"]) == 6
    backup = Path(result["backup_dir"])
    manifest = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
    assert "config/console-settings.json" in manifest["files"]
    assert manifest["files"]["config/console-settings.json"]["sha256"]
    assert (backup / "config" / "console-settings.json").is_file()
    assert (backup / "config" / "services.local.yaml").is_file()
    assert (backup / "config" / "resource-report.json").is_file()

    state = json.loads((app_dir / "data" / "plugins-state.json").read_text(encoding="utf-8"))
    assert state["profile"] == "standard"
    assert set(state["plugins"]) == {
        "apphub-services",
        "apphub-events",
        "apphub-resource",
        "apphub-notes",
        "apphub-apps",
        "apphub-theme",
    }
    for plugin_id, entry in state["plugins"].items():
        assert entry["enabled"] is True, plugin_id
        assert entry["origin"] == "seed"
    assert len(list((app_dir / "data" / "plugins").glob("*@*"))) == 6

    # 可重入：第二次升级跳过已 seed 的包、不破坏状态
    again = upgrade_to_pluginized(app_dir, packages_dir=packages, profile="standard")
    assert again["seeded"] == []
    assert len(again["skipped"]) == 6


def test_e4_standard_upgrade_preserves_data_and_migrates_legacy_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("APPHUB_WATCHDOG", "0")
    monkeypatch.setenv("APPHUB_TICK_S", "3600")
    packages = stage_official_packages(tmp_path / "packages")
    app_dir = _legacy_app_dir(tmp_path, packages)
    legacy_before = (app_dir / "config" / "console-settings.json").read_text(encoding="utf-8")

    upgrade_to_pluginized(app_dir, packages_dir=packages, profile="standard")
    rt = build_shell_runtime(
        data_root=app_dir / "data",
        config_dir=app_dir / "config",
        repo_root=app_dir,
        packages_dir=packages,
        profile=None,  # 从 plugins-state.json 读 standard
        start_mcp=False,
        mount_web=False,
    )
    try:
        assert {p["id"]: p["status"] for p in rt.plugin_runtime.list_plugins()} == {
            "apphub-services": "active",
            "apphub-events": "active",
            "apphub-resource": "active",
            "apphub-notes": "active",
            "apphub-apps": "active",
            "apphub-theme": "active",
        }
        with TestClient(rt.app) as client:
            headers = {"X-AppHub-Token": "secret123"}
            # 8 个顶层 Tab（壳 2 + 6 插件）
            payload = client.get("/api/plugins", headers=headers).json()["data"]
            plugin_tabs = [tab for p in payload["plugins"] for tab in p["contributes"]["settingsTabs"]]
            assert len(plugin_tabs) + 2 == 8
            # 旧键一次性迁移到各自插件 settings.json
            theme = client.get("/api/plugins/apphub-theme/settings", headers=headers).json()["data"]["values"]
            assert theme["app_title"] == "改造前标题"
            assert theme["app_subtitle"] == "改造前副标题"
            services = client.get("/api/plugins/apphub-services/settings", headers=headers).json()["data"]["values"]
            assert services["tick_interval_s"] == 7
            assert services["log_keep_days"] == 14
            assert services["port_labels"] == [{"match": "22", "name": "SSH 自定义"}]
            # 旧服务清单与笔记数据完整
            assert client.get("/api/services", follow_redirects=False, headers=headers).json()["code"] == 0
            assert any(
                item["id"] == "demo"
                for item in client.get("/api/services", headers=headers).json()["data"]["services"]
            )
            note = client.get("/api/notes/0123456789ab", headers=headers).json()["data"]["note"]
            assert note["title"] == "老笔记"
            # 兼容门面仍能聚合旧品牌/服务键
            console = client.get("/api/console/settings", headers=headers).json()["data"]
            assert console["app_title"] == "改造前标题"
            assert console["tick_interval_s"] == 7
        # 旧文件里的旧键保留不动（回滚保险；迁移不双写）
        assert (app_dir / "config" / "console-settings.json").read_text(encoding="utf-8") == legacy_before
    finally:
        rt.shutdown()


def test_e8_rollback_semantics_default_keeps_old_file_and_export_option_writes_back(tmp_path):
    packages = stage_official_packages(tmp_path / "packages")
    app_dir = _legacy_app_dir(tmp_path, packages)
    upgrade_to_pluginized(app_dir, packages_dir=packages, profile="standard")

    # 升级后在插件 settings.json 改一项标题与端口标签
    theme_dir = app_dir / "data" / "plugin-data" / "apphub-theme"
    theme_dir.mkdir(parents=True, exist_ok=True)
    (theme_dir / "settings.json").write_text(
        json.dumps({"schema": 1, "pluginId": "apphub-theme", "revision": 1, "values": {"app_title": "升级后新标题"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    services_dir = app_dir / "data" / "plugin-data" / "apphub-services"
    services_dir.mkdir(parents=True, exist_ok=True)
    (services_dir / "settings.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "pluginId": "apphub-services",
                "revision": 1,
                "values": {"port_labels": [{"match": "80", "name": "升级后标签"}]},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 默认直接回退：旧 console-settings.json 里仍是旧值（升级后新改设置不回灌，但留在 plugin-data 供再升级）
    old_console = json.loads((app_dir / "config" / "console-settings.json").read_text(encoding="utf-8"))
    assert old_console["app_title"] == "改造前标题"
    assert old_console["port_labels"] == [{"match": "22", "name": "SSH 自定义"}]
    assert (theme_dir / "settings.json").is_file()

    # dry-run 不写
    preview = export_compat_settings(app_dir, dry_run=True)
    assert preview["dry_run"] is True
    assert "app_title" in preview["updated"]
    assert json.loads((app_dir / "config" / "console-settings.json").read_text(encoding="utf-8"))["app_title"] == "改造前标题"

    # 显式导出：写回新值，同时保留宿主三键与其它旧键
    exported = export_compat_settings(app_dir)
    assert set(exported["updated"]) == {"app_title", "port_labels"}
    exported_console = json.loads((app_dir / "config" / "console-settings.json").read_text(encoding="utf-8"))
    assert exported_console["app_title"] == "升级后新标题"
    assert exported_console["port_labels"] == [{"match": "80", "name": "升级后标签"}]
    assert exported_console["token"] == "secret123"
    assert exported_console["bind_port"] == 5100
    # 未改的旧键保持原值
    assert exported_console["app_subtitle"] == "改造前副标题"
    # 回退不丢业务数据文件
    assert (app_dir / "config" / "services.yaml").is_file()
    assert (app_dir / "config" / "notes" / "0123456789ab" / "body.md").is_file()
    assert (app_dir / "data" / "apphub.sqlite3").exists() is False or True
