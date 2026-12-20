"""钉盘包识别规则与 AppItem yml 解析/生成测试。"""

from __future__ import annotations

import pytest

from apphub_apps_lib.dingtalk.appitem import (
    build_appitem_yaml,
    collect_drive_items,
    parse_appitem_raw,
    parse_appitem_text,
    parse_package_filename,
    safe_rel_path,
)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("DemoApp_1.2.3.zip", ("DemoApp", "1.2.3")),
        ("DemoLibTool_0101.zip", ("DemoLibTool", "0101")),
        ("DemoPack_20240101.zip", ("DemoPack", "20240101")),
        ("foo_bar_1.0.ZIP", ("foo_bar", "1.0")),
        ("AppBox-示例工具版-250331.zip", None),
        ("Project20250402-示例资料整理_Files.zip", None),
        ("no_version.zip", None),
        ("_1.0.zip", None),
        ("foo_.zip", None),
        ("foo_abc.zip", None),
        ("foo_1.0.rar", None),
    ],
)
def test_parse_package_filename_last_underscore_digit_suffix(filename, expected):
    assert parse_package_filename(filename) == expected


def test_parse_appitem_text_overrides_filename_defaults():
    text = """
Name: DemoApp 主控软件
Uri: DemoApp
Version: 1.2.3
InitFile: bin/DemoApp.exe
Description: 一体化仿真主控软件
Category: 主控软件
Size: 12.3 MB
IconDept: demoapp.png
AppItemTypeCode: 3
AppHubPlugin: true
Digest: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
"""
    item = parse_appitem_text(text, default_name="ignored", default_version="0.1")
    assert item["app_key"] == "DemoApp"
    assert item["name"] == "DemoApp 主控软件"
    assert item["version"] == "1.2.3"
    assert item["init_file"] == "bin/DemoApp.exe"
    assert item["category"] == "主控软件"
    assert item["description"] == "一体化仿真主控软件"
    assert item["plugin_hint"] is True
    assert item["digest"] == "a" * 64


def test_parse_appitem_wrappers_and_dangerous_init_file():
    wrapped = parse_appitem_text(
        "AppList:\n- Name: 测试应用\n  Version: 1.2.3\n  InitFile: ../evil.exe\n",
        default_name="Fallback",
    )
    assert wrapped["app_key"] == "测试应用"
    assert wrapped["name"] == "测试应用"
    assert wrapped["version"] == "1.2.3"
    assert wrapped["init_file"] == ""

    nested = parse_appitem_text("AppItem:\n  Name: 嵌套\n  Uri: Nested\n")
    assert nested["app_key"] == "Nested"
    assert nested["version"] == "0.1"

    with pytest.raises(ValueError):
        parse_appitem_text("NotAList: true")


def test_build_appitem_yaml_roundtrip_and_merge():
    text = build_appitem_yaml(
        name="DemoApp",
        uri="DemoApp",
        version="1.2.3",
        init_file="DemoApp.exe",
        description="主控软件",
        category="主控软件",
        size_text="12.3 MB",
        app_hub_plugin=True,
        existing={"IconDept": "keep-me", "Custom": "value"},
    )
    raw = parse_appitem_raw(text)
    assert raw["Name"] == "DemoApp"
    assert raw["Uri"] == "DemoApp"
    assert raw["Version"] == "1.2.3"
    assert raw["InitFile"] == "DemoApp.exe"
    assert raw["AppItemTypeCode"] == 3
    assert raw["AppHubPlugin"] is True
    assert raw["IconDept"] == "keep-me"
    assert raw["Custom"] == "value"


def test_safe_rel_path_rejects_escape_and_absolute():
    assert safe_rel_path("bin\\DemoApp.exe") == "bin/DemoApp.exe"
    assert safe_rel_path("../x.exe") == ""
    assert safe_rel_path("/abs/x.exe") == ""
    assert safe_rel_path("C:/abs/x.exe") == ""
    assert safe_rel_path("") == ""


def _file(name: str, node_id: str, folder_id: str = "f1", folder_path: str = "", size: int = 100):
    return {
        "node_id": node_id,
        "name": name,
        "size": size,
        "folder_id": folder_id,
        "folder_path": folder_path,
        "rel_path": f"{folder_path}/{name}" if folder_path else name,
    }


def test_collect_drive_items_filename_rule():
    files = [
        _file("DemoApp_1.2.3.zip", "zip-1", folder_path="示例应用目录", size=1048576),
        _file("readme.pdf", "pdf-1", folder_path="示例应用目录"),
        _file("AppBox-客户本地版-250331.zip", "zip-2", folder_path="软件部署和架构"),
    _file("Project20250402-示例资料整理_Files.zip", "zip-3"),
    ]
    result = collect_drive_items(files)
    assert result["warnings"] == []
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["app_key"] == "DemoApp"
    assert item["version"] == "1.2.3"
    assert item["init_file"] == "DemoApp.exe"
    assert item["item_type"] == 3
    assert item["extra"]["download_node_id"] == "zip-1"
    assert item["extra"]["source_kind"] == "filename"
    assert item["extra"]["rel_path"] == "示例应用目录/DemoApp_1.2.3.zip"
    assert item["extra"]["unverified"] is True


def test_collect_drive_items_exact_sidecar_yml_has_priority():
    files = [
        _file("DemoApp_1.2.3.zip", "zip-1", size=1000),
        _file("DemoApp_1.2.3.yml", "yml-1", size=100),
    ]
    yml = """
Name: 主控软件 DemoApp
Uri: DemoApp
Version: 1.2.3
InitFile: bin/DemoApp.exe
Description: 来自 yml 的描述
Category: 主控软件
IconDept: icon.png
AppItemTypeCode: 3
AppHubPlugin: true
"""
    result = collect_drive_items(files, read_yml=lambda node_id: yml)
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["name"] == "主控软件 DemoApp"
    assert item["description"] == "来自 yml 的描述"
    assert item["category"] == "主控软件"
    assert item["init_file"] == "bin/DemoApp.exe"
    assert item["extra"]["source_kind"] == "appitem"
    assert item["extra"]["yml_node_id"] == "yml-1"
    assert item["extra"]["plugin_hint"] is True


def test_collect_drive_items_sidecar_yml_makes_nonstandard_zip_recognizable():
    files = [
        _file("CustomerTool.zip", "zip-1", size=1000),
        _file("CustomerTool.yaml", "yml-1", size=100),
    ]
    result = collect_drive_items(
        files,
        read_yml=lambda _node_id: "Name: 客户工具\nUri: CustomerTool\nVersion: 3.2.1\nInitFile: CustomerTool.exe\n",
    )
    assert len(result["items"]) == 1
    assert result["items"][0]["app_key"] == "CustomerTool"
    assert result["items"][0]["version"] == "3.2.1"
    assert result["items"][0]["extra"]["source_kind"] == "appitem"


def test_collect_drive_items_sidecar_without_initfile_uses_uri_for_exe_hint():
    files = [
        _file("Demo_1.2.0.zip", "zip-1", size=1000),
        _file("Demo_1.2.0.yml", "yml-1", size=100),
    ]
    result = collect_drive_items(
        files,
        read_yml=lambda _node_id: "Name: 演示工具\nUri: Demo\nVersion: 1.2.0\n",
    )
    item = result["items"][0]
    assert item["name"] == "演示工具"
    assert item["init_file"] == "Demo.exe"
    assert item["extra"]["entry_hint"] == "Demo.exe"


def test_collect_drive_items_name_yml_fallback_checks_version_and_bad_yml_falls_back():
    files = [
        _file("DemoApp_1.2.3.zip", "zip-1"),
        _file("DemoApp.yml", "yml-1"),
    ]
    # 版本不一致的 <名称>.yml 不采用，退回文件名规则。
    mismatch = collect_drive_items(
        files,
        read_yml=lambda _node_id: "Name: DemoApp\nUri: DemoApp\nVersion: 9.9.9\n",
    )
    assert mismatch["items"][0]["version"] == "1.2.3"
    assert mismatch["items"][0]["extra"]["source_kind"] == "filename"
    assert mismatch["items"][0]["extra"]["yml_name"] == ""
    assert any("版本" in note for note in mismatch["warnings"])

    match = collect_drive_items(
        files,
        read_yml=lambda _node_id: "Name: DemoApp\nUri: DemoApp\nVersion: 1.2.3\nInitFile: DemoApp.exe\n",
    )
    assert match["items"][0]["extra"]["source_kind"] == "appitem"
    assert match["items"][0]["extra"]["yml_name"] == "DemoApp.yml"

    bad = collect_drive_items(files, read_yml=lambda _node_id: ":: invalid: [")
    assert bad["items"][0]["extra"]["source_kind"] == "filename"
    assert bad["items"][0]["extra"]["yml_name"] == ""
    assert any("解析失败" in note for note in bad["warnings"])


def test_collect_drive_items_duplicate_version_prefers_shallowest():
    files = [
        _file("DemoApp_1.2.3.zip", "zip-deep", folder_id="f2", folder_path="a/b"),
        _file("DemoApp_1.2.3.zip", "zip-shallow", folder_id="f1", folder_path="a"),
    ]
    result = collect_drive_items(files)
    assert len(result["items"]) == 1
    assert result["items"][0]["extra"]["download_node_id"] == "zip-shallow"
    assert any("重复" in note for note in result["warnings"])
