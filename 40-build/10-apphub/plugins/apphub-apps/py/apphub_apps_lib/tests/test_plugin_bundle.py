"""Task 7.1：`apphub.yaml` plugins 扩展、严格包标记识别与目录提示。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from apphub_apps_lib.deployments import manifest as manifest_mod
from apphub_apps_lib.plugin_bundle import detect_bundle_plugins, inspect_install_row
from apphub_apps_lib.repositories.client import parse_appbox_catalog
from apphub.application.shared.errors import (
    CODE_DEPLOY_MANIFEST,
    CODE_PLUGIN_PACKAGE,
    AppError,
)


def _write_plugin(
    root: Path,
    rel: str = "bundle",
    *,
    plugin_id: str = "test-bundle-plugin",
    version: str = "1.0.0",
    with_format: bool = False,
) -> Path:
    target = root / rel
    (target / "web").mkdir(parents=True, exist_ok=True)
    (target / "web" / "index.mjs").write_text("export default {}\n", encoding="utf-8")
    manifest = {
        "schema": 1,
        "id": plugin_id,
        "name": f"测试插件 {plugin_id}",
        "version": version,
        "apiVersion": "1",
        "activation": "startup",
        "entries": {"web": "web/index.mjs"},
        "contributes": {},
    }
    if with_format:
        manifest["format"] = "apphub-plugin"
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return target


def _write_yaml(root: Path, text: str, name: str = "apphub.yaml") -> None:
    (root / name).write_text(text, encoding="utf-8")


def test_yaml_path_declaration_and_fingerprint(tmp_path):
    _write_plugin(tmp_path)
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\n"
        "appId: demo\n"
        "version: '1.0.0'\n"
        "plugins:\n"
        "  - path: bundle\n",
    )

    parsed = manifest_mod.load_bundle_manifest(tmp_path)
    assert parsed is not None
    # 有非空 plugins 且未写 services：宽松按空列表处理，老包缺 key 仍报 6021
    assert parsed.services == ()
    assert len(parsed.plugins) == 1
    decl = parsed.plugins[0]
    assert decl.path == "bundle" and decl.manifest == ""
    assert decl.auto_enable is True and decl.depends_on_app is True
    definition = parsed.to_definition()
    assert definition["plugins"] == [
        {"path": "bundle", "manifest": "", "auto_enable": True, "depends_on_app": True}
    ]

    info = detect_bundle_plugins(tmp_path)
    assert info["source"] == "yaml"
    assert [item["id"] for item in info["plugins"]] == ["test-bundle-plugin"]
    assert info["plugins"][0]["relative_path"] == "bundle"
    assert info["plugins"][0]["auto_enable"] is True

    # 声明变化（auto_enable）必须改变指纹
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\n"
        "appId: demo\n"
        "version: '1.0.0'\n"
        "plugins:\n"
        "  - path: bundle\n"
        "    auto_enable: false\n",
    )
    changed = manifest_mod.load_bundle_manifest(tmp_path)
    assert changed is not None
    assert changed.fingerprint != parsed.fingerprint
    assert changed.plugins[0].auto_enable is False


def test_yaml_manifest_declaration(tmp_path):
    _write_plugin(tmp_path)
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\n"
        "appId: demo\n"
        "version: '1.0.0'\n"
        "services: []\n"
        "plugins:\n"
        "  - manifest: bundle/manifest.json\n"
        "    auto_enable: false\n"
        "    depends_on_app: false\n",
    )
    parsed = manifest_mod.load_bundle_manifest(tmp_path)
    assert parsed is not None
    assert parsed.plugins[0].manifest == "bundle/manifest.json"
    assert parsed.plugins[0].auto_enable is False
    assert parsed.plugins[0].depends_on_app is False

    info = detect_bundle_plugins(tmp_path)
    assert info["source"] == "yaml"
    assert info["plugins"][0]["auto_enable"] is False
    assert info["plugins"][0]["depends_on_app"] is False


@pytest.mark.parametrize(
    "plugins_yaml",
    [
        # 同时给 path 与 manifest
        "  - path: bundle\n    manifest: bundle/manifest.json\n",
        # 都不给
        "  - auto_enable: true\n",
        # 未知键
        "  - path: bundle\n    priority: 10\n",
        # 字段类型错（字符串布尔）
        "  - path: bundle\n    auto_enable: 'yes'\n",
        # 路径越界
        "  - path: ../outside\n",
        # 绝对路径
        "  - path: /etc/passwd\n",
        # 类型不是字符串
        "  - manifest: 123\n",
    ],
)
def test_plugins_declaration_errors_are_6033(tmp_path, plugins_yaml):
    _write_plugin(tmp_path)
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\n"
        "appId: demo\n"
        "version: '1.0.0'\n"
        "plugins:\n" + plugins_yaml,
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(tmp_path)
    assert info.value.code == CODE_PLUGIN_PACKAGE

    with pytest.raises(AppError) as info2:
        detect_bundle_plugins(tmp_path)
    assert info2.value.code == CODE_PLUGIN_PACKAGE


def test_services_default_rules(tmp_path):
    # 非空 plugins 可省 services
    _write_plugin(tmp_path)
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\nappId: demo\nversion: '1'\nplugins:\n  - path: bundle\n",
    )
    assert manifest_mod.load_bundle_manifest(tmp_path).services == ()

    # 显式给了 services 必须仍是 list
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\nappId: demo\nversion: '1'\nservices: {}\nplugins:\n  - path: bundle\n",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(tmp_path)
    assert info.value.code == CODE_DEPLOY_MANIFEST

    # 空 plugins 等于没声明：老包缺 services 仍 6021
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\nappId: demo\nversion: '1'\nplugins: []\n",
    )
    with pytest.raises(AppError) as info2:
        manifest_mod.load_bundle_manifest(tmp_path)
    assert info2.value.code == CODE_DEPLOY_MANIFEST

    # 老包 services: [] 正常
    _write_yaml(tmp_path, "schemaVersion: 1\nappId: demo\nversion: '1'\nservices: []\n")
    assert manifest_mod.load_bundle_manifest(tmp_path).services == ()


def test_yaml_yml_conflict_and_syntax_error_are_6021(tmp_path):
    _write_plugin(tmp_path)
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\nappId: demo\nversion: '1'\nplugins:\n  - path: bundle\n",
        name="apphub.yaml",
    )
    _write_yaml(
        tmp_path,
        "schemaVersion: 1\nappId: demo\nversion: '1'\nplugins:\n  - path: bundle\n",
        name="apphub.yml",
    )
    with pytest.raises(AppError) as info:
        manifest_mod.load_bundle_manifest(tmp_path)
    assert info.value.code == CODE_DEPLOY_MANIFEST
    with pytest.raises(AppError) as info2:
        detect_bundle_plugins(tmp_path)
    assert info2.value.code == CODE_DEPLOY_MANIFEST

    (tmp_path / "apphub.yml").unlink()
    _write_yaml(tmp_path, "schemaVersion: 1\n  bad: [unclosed\n")
    with pytest.raises(AppError) as info3:
        manifest_mod.load_bundle_manifest(tmp_path)
    assert info3.value.code == CODE_DEPLOY_MANIFEST
    with pytest.raises(AppError) as info4:
        detect_bundle_plugins(tmp_path)
    assert info4.value.code == CODE_DEPLOY_MANIFEST


def test_root_manifest_requires_format_marker(tmp_path):
    # 普通软件 manifest.json（没有 format）必须被忽略
    _write_plugin(
        tmp_path, ".", plugin_id="plain-app", version="1.0.0", with_format=False
    )
    info = detect_bundle_plugins(tmp_path)
    assert info["source"] == "none"
    assert info["plugins"] == []

    # 带硬标记才识别为「包根即插件目录」
    _write_plugin(
        tmp_path, ".", plugin_id="root-plugin", version="2.0.0", with_format=True
    )
    info2 = detect_bundle_plugins(tmp_path)
    assert info2["source"] == "root_manifest"
    assert [item["id"] for item in info2["plugins"]] == ["root-plugin"]
    assert info2["plugins"][0]["version"] == "2.0.0"
    assert info2["plugins"][0]["relative_path"] == ""

    # 有 format 但清单字段非法 → 6033
    raw = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    raw["entries"] = {"web": "web/missing.mjs"}
    (tmp_path / "manifest.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(AppError) as err:
        detect_bundle_plugins(tmp_path)
    assert err.value.code == CODE_PLUGIN_PACKAGE


def test_plain_zip_directory_returns_empty(tmp_path):
    (tmp_path / "readme.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "manifest.json").write_text(
        json.dumps({"name": "nested", "version": "1"}), encoding="utf-8"
    )
    info = detect_bundle_plugins(tmp_path)
    assert info == {"source": "none", "plugins": []}
    assert inspect_install_row({"install_path": str(tmp_path)}) == {
        "source": "none",
        "plugins": [],
    }
    assert inspect_install_row({"install_path": str(tmp_path / "missing")}) == {
        "source": "none",
        "plugins": [],
    }
    assert inspect_install_row({}) == {"source": "none", "plugins": []}


def test_appbox_catalog_plugin_hint(tmp_path):
    text = (
        "AppList:\n"
        "  - Name: 含插件应用\n"
        "    Uri: WithPlugin\n"
        "    Version: '1.0'\n"
        "    AppItemTypeCode: 0\n"
        "    AppHubPlugin: true\n"
        "  - Name: 普通应用\n"
        "    Uri: PlainApp\n"
        "    Version: '1.0'\n"
        "    AppItemTypeCode: 0\n"
        "  - Name: 明确关闭\n"
        "    Uri: FalsePlugin\n"
        "    Version: '1.0'\n"
        "    AppHubPlugin: false\n"
    )
    items = parse_appbox_catalog(text)
    by_key = {item["app_key"]: item for item in items}
    assert by_key["WithPlugin"]["extra"]["plugin_hint"] is True
    # 老仓库没有此键：false（bool），不是缺失/None
    assert by_key["PlainApp"]["extra"]["plugin_hint"] is False
    assert by_key["FalsePlugin"]["extra"]["plugin_hint"] is False
