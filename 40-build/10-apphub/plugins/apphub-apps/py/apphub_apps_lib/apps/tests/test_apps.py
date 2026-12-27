"""P3 本地应用：导入（引用/复制/zip）、入口探测、打开、版本切换、旧 AppBox 导入。"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import webbrowser
import zipfile
from pathlib import Path

import pytest

from apphub_apps_lib.outbound.app_paths import AppPaths
from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore
from apphub_apps_lib.apps import bundle_util
from apphub_apps_lib.apps.usecase import AppService
from apphub.application.shared.errors import (
    CODE_APP_INVALID,
    CODE_APP_NOT_FOUND,
    CODE_BAD_REQUEST,
    AppError,
)


def make_service(tmp_path: Path) -> tuple[AppService, SqliteStore, AppPaths]:
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    paths = AppPaths(tmp_path / "data")
    return AppService(store, paths), store, paths


def make_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def test_safe_posix_file_mode_keeps_exec_but_strips_group_other_write():
    assert bundle_util._safe_posix_file_mode(0o777) == 0o755
    assert bundle_util._safe_posix_file_mode(0o644) == 0o644
    assert bundle_util._safe_posix_file_mode(0) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX 执行位在 Windows 上不可直接验证")
def test_safe_extract_zip_preserves_unix_executable_bit(tmp_path):
    archive_path = tmp_path / "demo_1.0.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        info = zipfile.ZipInfo("start.sh")
        info.external_attr = 0o100777 << 16
        archive.writestr(info, "#!/bin/sh\necho hi\n")

    bundle_util.safe_extract_zip(archive_path, tmp_path / "out")

    mode = (tmp_path / "out" / "start.sh").stat().st_mode
    assert mode & stat.S_IXUSR
    assert not mode & stat.S_IWGRP
    assert not mode & stat.S_IWOTH


APPHUB_YAML = """\
schemaVersion: 1
appId: demo
version: "1.0"
entry: demo.exe
services:
  - id: api
    label: Demo API
    default_mode: run
    modes:
      run:
        executable: demo.exe
  - id: worker
    label: Demo Worker
    default_mode: run
    modes:
      run:
        executable: demo.exe
"""


def test_import_reference_exe_detects_entry_and_version(tmp_path):
    service, _, _ = make_service(tmp_path)
    source = tmp_path / "tools" / "MyTool.exe"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"MZ-not-a-real-pe")

    result = service.import_app({"path": str(source), "kind": "reference"})
    app = result["app"]
    install = result["install"]
    assert result["created"] is True
    assert app["id"] == "mytool"
    assert app["name"] == "MyTool"
    assert app["active_install_id"] == install["id"]
    assert install["kind"] == "reference"
    assert install["risk"] == "reference"
    assert install["entry"] == "MyTool.exe"
    assert install["install_path"] == str(source.resolve())
    assert re.match(r"^\d{2}\.\d{4}\.\d{6}$", install["version"])
    assert result["bundle"] == {"present": False, "services": []}


def test_import_copy_directory_detects_start_script(tmp_path):
    service, _, paths = make_service(tmp_path)
    source = tmp_path / "DemoApp"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "helper.exe").write_bytes(b"helper")
    (source / "start.bat").write_text("@echo off\n", encoding="utf-8")

    result = service.import_app(
        {"path": str(source), "kind": "copy", "name": "Demo", "version": "1.2.0"}
    )
    install = result["install"]
    assert install["kind"] == "managed"
    assert install["entry"] == "start.bat"
    assert install["version"] == "1.2.0"
    target = Path(install["install_path"])
    assert paths.apps.resolve() in target.resolve().parents
    assert (target / "bin" / "helper.exe").is_file()
    assert (target / "start.bat").is_file()
    # 原目录一个字节都不改
    assert (source / "bin" / "helper.exe").is_file()


def test_import_directory_finds_single_recursive_exe(tmp_path):
    service, _, _ = make_service(tmp_path)
    source = tmp_path / "Nested"
    (source / "bin").mkdir(parents=True)
    (source / "bin" / "only.exe").write_bytes(b"x")
    result = service.import_app({"path": str(source), "kind": "reference"})
    assert result["install"]["entry"] == "bin/only.exe"


def test_import_zip_extracts_and_reads_bundle_manifest(tmp_path):
    service, _, paths = make_service(tmp_path)
    archive = make_zip(
        tmp_path / "demo_1.0.zip",
        {"demo.exe": b"exe", "apphub.yaml": APPHUB_YAML.encode("utf-8")},
    )
    result = service.import_app({"path": str(archive), "kind": "reference"})
    install = result["install"]
    assert install["kind"] == "managed"
    assert install["entry"] == "demo.exe"
    assert install["risk"] == "verified"
    target = Path(install["install_path"])
    assert paths.apps.resolve() in target.resolve().parents
    assert (target / "demo.exe").is_file()
    assert result["bundle"] == {"present": True, "services": ["api", "worker"]}
    assert result["app"]["has_bundle"] is True
    assert result["app"]["bundle_services"] == ["api", "worker"]
    assert archive.is_file()  # 原压缩包保留


def test_import_same_zip_twice_is_idempotent(tmp_path):
    service, _, _ = make_service(tmp_path)
    archive = make_zip(tmp_path / "demo_1.0.zip", {"demo.exe": b"exe"})
    first = service.import_app(
        {"path": str(archive), "kind": "reference", "name": "Demo", "version": "1.0"}
    )
    second = service.import_app(
        {"path": str(archive), "kind": "reference", "name": "Demo", "version": "1.0"}
    )
    assert first["app"]["id"] == second["app"]["id"]
    assert first["install"]["id"] == second["install"]["id"]
    assert first["created"] is True
    assert second["created"] is False
    app = service.get_app(first["app"]["id"])
    assert len(app["installs"]) == 1


def test_import_zip_with_conflicting_manifest_not_present(tmp_path):
    service, _, _ = make_service(tmp_path)
    archive = make_zip(
        tmp_path / "conflict.zip",
        {
            "demo.exe": b"exe",
            "apphub.yaml": APPHUB_YAML.encode("utf-8"),
            "apphub.yml": APPHUB_YAML.encode("utf-8"),
        },
    )
    result = service.import_app({"path": str(archive), "kind": "copy"})
    assert result["bundle"] == {"present": False, "services": []}
    assert result["app"]["has_bundle"] is False


def test_open_reference_missing_returns_app_invalid(tmp_path):
    service, _, _ = make_service(tmp_path)
    source = tmp_path / "gone.exe"
    source.write_bytes(b"x")
    result = service.import_app({"path": str(source), "kind": "reference"})
    source.unlink()
    with pytest.raises(AppError) as exc:
        service.open_app(result["app"]["id"])
    assert exc.value.code == CODE_APP_INVALID


def test_open_url_shortcut_uses_browser(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path)
    shortcut = tmp_path / "site.url"
    shortcut.write_text("[InternetShortcut]\nURL=https://example.invalid/demo\n", encoding="utf-8")
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)
    result = service.import_app({"path": str(shortcut), "kind": "reference", "name": "Site"})
    opened_result = service.open_app(result["app"]["id"])
    assert opened_result["method"] == "url"
    assert opened_result["path"] == "https://example.invalid/demo"
    assert opened == ["https://example.invalid/demo"]


def test_open_exe_uses_structured_argv(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path)
    source = tmp_path / "tool.exe"
    source.write_bytes(b"exe")
    captured: list[dict] = []

    class FakePopen:
        def __init__(self, argv, cwd=None, **kwargs):
            captured.append({"argv": argv, "cwd": cwd, "kwargs": kwargs})

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    result = service.import_app(
        {
            "path": str(source),
            "kind": "copy",
            "name": "Tool",
            "version": "2.0",
            "args": ["--port", "8080", "中文 参数"],
        }
    )
    opened = service.open_app(result["app"]["id"])
    assert opened["method"] == "process"
    assert captured and captured[0]["argv"][0].endswith("tool.exe")
    assert captured[0]["argv"][1:] == ["--port", "8080", "中文 参数"]
    assert captured[0]["cwd"] == result["install"]["install_path"]


def test_detect_entry_prefers_posix_start_sh_and_runnable_binary(tmp_path, monkeypatch):
    (tmp_path / "start.bat").write_text("@echo off\n", encoding="utf-8")
    (tmp_path / "start.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    monkeypatch.setattr(bundle_util, "_is_posix", lambda: True)

    assert bundle_util.detect_entry_in_dir(tmp_path) == "start.sh"

    (tmp_path / "start.bat").unlink()
    (tmp_path / "start.sh").unlink()
    (tmp_path / "DemoApp").write_bytes(b"\x7fELF\x02\x01\x01\x00")
    monkeypatch.setattr(bundle_util, "_is_executable", lambda path: True)
    assert bundle_util.detect_entry_in_dir(tmp_path) == "DemoApp"


def test_open_start_sh_uses_bin_sh_on_posix(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path)
    script = tmp_path / "start.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    imported = service.import_app(
        {
            "path": str(script),
            "kind": "copy",
            "name": "ShellDemo",
            "version": "1.0",
            "args": ["--port", "8080"],
        }
    )
    captured: list[list[str]] = []

    class FakePopen:
        def __init__(self, argv, cwd=None, **kwargs):
            captured.append(list(argv))

    monkeypatch.setattr("apphub_apps_lib.apps.usecase._is_posix", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    opened = service.open_app(imported["app"]["id"])

    assert opened["method"] == "process"
    assert captured[0][0] == "/bin/sh"
    assert captured[0][1].endswith("start.sh")
    assert captured[0][2:] == ["--port", "8080"]


def test_activate_version_and_patch_app(tmp_path):
    service, _, _ = make_service(tmp_path)
    v1 = tmp_path / "v1.exe"
    v2 = tmp_path / "v2.exe"
    v1.write_bytes(b"one")
    v2.write_bytes(b"two")
    first = service.import_app(
        {"path": str(v1), "kind": "copy", "name": "Demo", "version": "1.0"}
    )
    second = service.import_app(
        {"path": str(v2), "kind": "copy", "name": "Demo", "version": "2.0"}
    )
    app_id = first["app"]["id"]
    assert service.get_app(app_id)["active_install_id"] == second["install"]["id"]
    app = service.activate_version(app_id, first["install"]["id"])
    assert app["active_install_id"] == first["install"]["id"]
    by_id = {item["id"]: item for item in app["installs"]}
    assert by_id[first["install"]["id"]]["active"] is True
    assert by_id[second["install"]["id"]]["active"] is False

    patched = service.patch_app(
        app_id, {"name": "新名字", "category": "工具", "description": "说明"}
    )
    assert patched["name"] == "新名字"
    assert patched["category"] == "工具"
    assert patched["description"] == "说明"
    assert service.list_apps(q="新名字")["apps"][0]["id"] == app_id


def test_open_install_and_package_directories(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path)
    monkeypatch.setattr("apphub_apps_lib.apps.usecase._is_windows", lambda: True)
    source_dir = tmp_path / "DemoPkg"
    source_dir.mkdir()
    (source_dir / "Demo.exe").write_bytes(b"exe")
    (source_dir / "readme.txt").write_text("hi", encoding="utf-8")
    imported = service.import_app(
        {"path": str(source_dir), "kind": "copy", "name": "目录应用", "version": "1.2.3"}
    )
    app_id = imported["app"]["id"]
    install_id = imported["install"]["id"]
    install_dir = Path(imported["install"]["install_path"]).resolve()
    launched: list[list[str]] = []

    class FakePopen:
        def __init__(self, argv, *args, **kwargs):
            launched.append(list(argv))

    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    install_result = service.open_app(app_id, install_id, target="install_dir")
    assert install_result["method"] == "folder"
    assert install_result["path"] == str(install_dir)
    assert launched[-1][0] == "explorer"
    assert launched[-1][1].startswith("/select,")
    assert Path(launched[-1][1][len("/select,") :]).name == "Demo.exe"

    package_result = service.open_app(app_id, install_id, target="package_dir")
    assert package_result["method"] == "folder"
    assert package_result["path"] == str(install_dir)
    assert launched[-1] == ["explorer", str(install_dir)]

    # 打开目录不改变当前激活版本、不刷新最近使用时间
    refreshed = service.get_app(app_id)
    assert refreshed["active_install_id"] == install_id
    assert refreshed["last_used_at"] == 0.0

    with pytest.raises(AppError) as exc:
        service.open_app(app_id, install_id, target="unknown")
    assert exc.value.code == CODE_BAD_REQUEST


def test_copy_package_zip_and_file_with_unique_name(tmp_path):
    service, _, _ = make_service(tmp_path)
    source_dir = tmp_path / "DemoPkg"
    source_dir.mkdir()
    (source_dir / "demo.exe").write_bytes(b"exe")
    (source_dir / "data.txt").write_text("data", encoding="utf-8")
    imported = service.import_app(
        {"path": str(source_dir), "kind": "copy", "name": "示例 应用", "version": "1.2.3"}
    )
    dest = tmp_path / "out"
    first = service.copy_package(imported["app"]["id"], imported["install"]["id"], str(dest))
    assert first["copied"] is True
    assert first["kind"] == "zip"
    target = Path(first["path"])
    assert target.is_file() and target.suffix == ".zip"
    with zipfile.ZipFile(target) as archive:
        assert {"demo.exe", "data.txt"} <= set(archive.namelist())
    second = service.copy_package(imported["app"]["id"], imported["install"]["id"], str(dest))
    assert Path(second["path"]).name != target.name
    assert Path(second["path"]).is_file()

    tool = tmp_path / "tool.exe"
    tool.write_bytes(b"tool")
    single = service.import_app(
        {"path": str(tool), "kind": "reference", "name": "Tool", "version": "2.0"}
    )
    copied_file = service.copy_package(
        single["app"]["id"], single["install"]["id"], str(tmp_path / "out2")
    )
    assert copied_file["kind"] == "file"
    assert copied_file["filename"] == "tool.exe"
    assert Path(copied_file["path"]).read_bytes() == b"tool"

    with pytest.raises(AppError) as exc:
        service.copy_package(single["app"]["id"], single["install"]["id"], "relative\\dir")
    assert exc.value.code == CODE_BAD_REQUEST
    with pytest.raises(AppError) as exc2:
        service.copy_package(
            imported["app"]["id"],
            imported["install"]["id"],
            str(Path(imported["install"]["install_path"]) / "inside"),
        )
    assert exc2.value.code == CODE_BAD_REQUEST
    with pytest.raises(AppError) as exc3:
        service.copy_package(single["app"]["id"], single["install"]["id"], str(tmp_path / "bad\x00dir"))
    assert exc3.value.code == CODE_BAD_REQUEST


def test_list_apps_sorts_and_open_updates_last_used(tmp_path, monkeypatch):
    service, store, _ = make_service(tmp_path)

    def add_app(name: str, category: str, installed_at: float, last_used: float = 0.0) -> str:
        source = tmp_path / f"{name}.exe"
        source.write_bytes(b"x")
        result = service.import_app(
            {
                "path": str(source),
                "kind": "copy",
                "name": name,
                "version": "1.0",
                "category": category,
            }
        )
        app_id = result["app"]["id"]
        store.execute(
            "UPDATE apps SET created_at = ?, updated_at = ?, last_used_at = ? WHERE id = ?",
            (installed_at, installed_at, last_used, app_id),
        )
        store.execute(
            "UPDATE installs SET created_at = ?, updated_at = ? WHERE app_id = ?",
            (installed_at, installed_at, app_id),
        )
        return app_id

    beta = add_app("Beta", "zeta", 100.0)
    alpha = add_app("Alpha", "beta", 300.0)
    gamma = add_app("Gamma", "", 200.0, last_used=500.0)

    def ordered(sort: str) -> list[str]:
        return [item["id"] for item in service.list_apps(sort=sort)["apps"]]

    assert ordered("recent") == [gamma, alpha, beta]
    assert ordered("installed_desc") == [alpha, gamma, beta]
    assert ordered("installed_asc") == [beta, gamma, alpha]
    assert ordered("category") == [alpha, beta, gamma]
    assert ordered("name") == [alpha, beta, gamma]
    # 非法排序值回退默认最近使用
    assert ordered("unknown") == [gamma, alpha, beta]

    first = service.list_apps()["apps"][0]
    assert first["last_used_at"] == 500.0
    assert first["installed_at"] == 200.0

    launched: list[list[str]] = []

    class FakePopen:
        def __init__(self, argv, *args, **kwargs):
            launched.append(list(argv))

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    service.open_app(beta, service.get_app(beta)["active_install_id"])
    assert launched
    assert service.get_app(beta)["last_used_at"] > 500.0
    assert ordered("recent")[0] == beta


def _write_old_appbox_config(tmp_path: Path) -> tuple[Path, Path]:
    config_dir = tmp_path / "oldbox"
    workspace = tmp_path / "AppBoxData"
    (workspace / "Demo" / "1.0").mkdir(parents=True)
    (workspace / "Demo" / "1.0" / "demo.exe").write_bytes(b"exe")
    (workspace / "tool.exe").write_bytes(b"tool")
    config_list = workspace / "ConfigAppList.yml"
    config_list.write_text(
        """\
AppList:
  - Name: Demo
    Uri: Demo
    Version: "1.0"
    InitFile: demo.exe
    Description: 演示应用
    Category: 演示
    AppItemTypeCode: 0
    Size: 1 MB
    IconDept: ""
  - Name: Tool
    Uri: Tool
    Version: "2.5"
    InitFile: tool.exe
    Description: 单文件工具
    Category: 工具
    AppItemTypeCode: 2
    Size: 2 KB
  - Name: Missing
    Uri: Missing
    Version: "1.0"
    InitFile: missing.exe
    AppItemTypeCode: 2
""",
        encoding="utf-8",
    )
    config_dir.mkdir(parents=True)
    config_file = config_dir / "ConfigAppBox.yml"
    config_file.write_text(
        """\
ConfigWorkSpaceDir:
  LocalURIs:
    - ../AppBoxData
  RemoteURIs: []
""",
        encoding="utf-8",
    )
    return config_file, workspace


def test_appbox_preview_and_import_readonly_with_duplicate(tmp_path):
    service, _, _ = make_service(tmp_path)
    config_file, _ = _write_old_appbox_config(tmp_path)
    original_box = config_file.read_bytes()
    original_list = (config_file.parent.parent / "AppBoxData" / "ConfigAppList.yml").read_bytes()

    preview = service.appbox_preview(str(config_file))
    assert preview["found"] is True
    assert len(preview["items"]) == 2
    assert len(preview["skipped"]) == 1
    assert all(item["duplicate"] is False for item in preview["items"])
    by_name = {item["name"]: item for item in preview["items"]}
    assert by_name["Demo"]["entry"] == "demo.exe"
    assert by_name["Tool"]["kind"] == "reference"
    # 预览不改任何原文件
    assert config_file.read_bytes() == original_box
    assert (
        config_file.parent.parent / "AppBoxData" / "ConfigAppList.yml"
    ).read_bytes() == original_list

    imported = service.appbox_import(str(config_file), confirm=True)
    assert len(imported["imported"]) == 2
    assert imported["duplicates"] == []
    assert len(imported["skipped"]) == 1
    assert config_file.read_bytes() == original_box

    second_preview = service.appbox_preview(str(config_file))
    assert all(item["duplicate"] is True for item in second_preview["items"])
    again = service.appbox_import(str(config_file), confirm=True)
    assert again["imported"] == []
    assert len(again["duplicates"]) == 2
    assert config_file.read_bytes() == original_box


def test_appbox_import_requires_confirm(tmp_path):
    service, _, _ = make_service(tmp_path)
    config_file, _ = _write_old_appbox_config(tmp_path)
    with pytest.raises(AppError) as exc:
        service.appbox_import(str(config_file), confirm=False)
    assert exc.value.code == CODE_BAD_REQUEST


def test_appbox_preview_missing_config_found_false(tmp_path):
    service, _, _ = make_service(tmp_path)
    preview = service.appbox_preview(str(tmp_path / "nope.yml"))
    assert preview["found"] is False
    assert preview["items"] == []


def test_upload_sanitizes_filename_and_writes_under_uploads(tmp_path):
    service, _, paths = make_service(tmp_path)
    saved = service.save_upload("../../evil.exe", b"payload")
    target = Path(saved["path"])
    assert saved["filename"] == "evil.exe"
    assert saved["size"] == 7
    assert paths.uploads.resolve() in target.resolve().parents
    assert target.read_bytes() == b"payload"


def test_open_missing_app_returns_not_found(tmp_path):
    service, _, _ = make_service(tmp_path)
    with pytest.raises(AppError) as exc:
        service.open_app("no-such-app")
    assert exc.value.code == CODE_APP_NOT_FOUND
def test_sanitize_filename_windows_reserved_names():
    from apphub_apps_lib.apps.bundle_util import sanitize_filename

    assert sanitize_filename("CON") == "_CON"
    assert sanitize_filename("nul.txt") == "_nul.txt"
    assert sanitize_filename("COM1") == "_COM1"
    assert sanitize_filename("demo.exe.") == "demo.exe"
    assert sanitize_filename("  ") == "app.bin"


def test_bundle_and_time_fields_are_per_install_version(tmp_path):
    service, _, _ = make_service(tmp_path)
    with_manifest = tmp_path / "WithManifest"
    with_manifest.mkdir()
    (with_manifest / "demo.exe").write_bytes(b"exe")
    (with_manifest / "apphub.yaml").write_text(APPHUB_YAML, encoding="utf-8")
    without_manifest = tmp_path / "WithoutManifest"
    without_manifest.mkdir()
    (without_manifest / "demo.exe").write_bytes(b"exe")

    first = service.import_app(
        {
            "path": str(with_manifest),
            "kind": "reference",
            "name": "BundleDemo",
            "version": "1.0.0",
        }
    )
    second = service.import_app(
        {
            "path": str(without_manifest),
            "kind": "reference",
            "name": "BundleDemo",
            "version": "2.0.0",
        }
    )
    app_id = first["app"]["id"]
    assert first["install"]["has_bundle"] is True
    assert first["install"]["bundle_services"] == ["api", "worker"]
    assert first["install"]["updated_at"] > 0
    assert second["install"]["has_bundle"] is False
    assert second["install"]["bundle_services"] == []

    app = service.get_app(app_id)
    assert app["created_at"] > 0
    assert app["updated_at"] > 0
    # 当前版本是第二个（无清单），顶层摘要与当前版本一致
    assert app["active_install_id"] == second["install"]["id"]
    assert app["has_bundle"] is False
    assert app["bundle_services"] == []
    by_version = {item["version"]: item for item in app["installs"]}
    assert by_version["1.0.0"]["has_bundle"] is True
    assert by_version["1.0.0"]["bundle_services"] == ["api", "worker"]
    assert by_version["1.0.0"]["created_at"] > 0
    assert by_version["1.0.0"]["updated_at"] > 0
    assert by_version["2.0.0"]["has_bundle"] is False
    assert by_version["2.0.0"]["bundle_services"] == []

    # 切到带清单的版本后，顶层摘要跟着当前版本走
    switched = service.activate_version(app_id, first["install"]["id"])
    assert switched["has_bundle"] is True
    assert switched["bundle_services"] == ["api", "worker"]


def test_invalid_or_empty_bundle_manifest_does_not_fail_app_list(tmp_path):
    service, _, _ = make_service(tmp_path)
    cases = {
        "empty": "schemaVersion: 1\nappId: demo\nversion: '1'\nservices: []\n",
        "missing-id": "services:\n  - label: 无标识\n  - id: '   '\n",
        "broken-yaml": "services: [:::\n  - id: api\n",
        "not-a-mapping": "- just\n- a\n- list\n",
    }
    for name, text in cases.items():
        root = tmp_path / f"Bad-{name}"
        root.mkdir()
        (root / "demo.exe").write_bytes(b"exe")
        (root / "apphub.yaml").write_text(text, encoding="utf-8")
        result = service.import_app(
            {
                "path": str(root),
                "kind": "reference",
                "name": f"Bad-{name}",
                "version": "1.0",
            }
        )
        assert result["bundle"] == {"present": False, "services": []}
        assert result["install"]["has_bundle"] is False
        assert result["install"]["bundle_services"] == []

    # 两份清单并存属于冲突，也不应抛错或当成可部署
    conflict = tmp_path / "Conflict"
    conflict.mkdir()
    (conflict / "demo.exe").write_bytes(b"exe")
    (conflict / "apphub.yaml").write_text(APPHUB_YAML, encoding="utf-8")
    (conflict / "apphub.yml").write_text(APPHUB_YAML, encoding="utf-8")
    conflict_result = service.import_app(
        {"path": str(conflict), "kind": "reference", "name": "Conflict", "version": "1.0"}
    )
    assert conflict_result["install"]["has_bundle"] is False

    listed = service.list_apps()
    assert len(listed["apps"]) == len(cases) + 1
    for app in listed["apps"]:
        assert app["has_bundle"] is False
        assert app["installs"][0]["has_bundle"] is False
        assert app["installs"][0]["bundle_services"] == []


def test_bundle_manifest_is_cached_until_manifest_changes(tmp_path, monkeypatch):
    service, _, _ = make_service(tmp_path)
    root = tmp_path / "Cached"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"exe")
    manifest_path = root / "apphub.yaml"
    manifest_path.write_text(APPHUB_YAML, encoding="utf-8")
    imported = service.import_app(
        {"path": str(root), "kind": "copy", "name": "CachedDemo", "version": "1.0"}
    )
    app_id = imported["app"]["id"]
    install_path = Path(imported["install"]["install_path"])
    manifest_path = install_path / "apphub.yaml"

    calls: list[Path] = []
    original = bundle_util.read_bundle_manifest

    def counting(directory):
        calls.append(Path(directory))
        return original(directory)

    monkeypatch.setattr(bundle_util, "read_bundle_manifest", counting)

    # 导入时已解析并缓存；清单文件未变时再刷列表不重复读 YAML
    assert service.list_apps()["apps"][0]["installs"][0]["bundle_services"] == ["api", "worker"]
    assert service.get_app(app_id)["installs"][0]["bundle_services"] == ["api", "worker"]
    assert calls == []

    # 文件改动（大小/签名变化）后缓存失效并重新识别
    manifest_path.write_text(APPHUB_YAML.replace("id: worker", "id: worker2"), encoding="utf-8")
    refreshed = service.get_app(app_id)
    assert len(calls) == 1
    assert refreshed["installs"][0]["bundle_services"] == ["api", "worker2"]


def _insert_catalog_icon(
    store: SqliteStore,
    *,
    source_id: str,
    app_key: str,
    version: str,
    icon: str,
) -> None:
    store.execute(
        "INSERT OR REPLACE INTO source_catalog "
        "(source_id, app_key, version, name, category, description, init_file, item_type, "
        "size_text, icon, digest, extra_json, updated_at) "
        "VALUES (?, ?, ?, ?, '', '', '', 0, '', ?, '', '{}', 1.0)",
        (source_id, app_key, version, app_key, icon),
    )


def test_install_icon_falls_back_to_catalog_embedded_bitmap(tmp_path, monkeypatch):
    service, store, _ = make_service(tmp_path)
    root = tmp_path / "IconApp"
    root.mkdir()
    (root / "demo.exe").write_bytes(b"exe")
    png_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    _insert_catalog_icon(
        store, source_id="src-1", app_key="Demo", version="1.0.0", icon=png_uri
    )

    install = service.register_managed_install(
        app_id="src-1-demo",
        app_key="Demo",
        version="1.0.0",
        name="Demo",
        install_path=str(root),
        entry="demo.exe",
        source_id="src-1",
    )
    app = service.get_app("src-1-demo")
    assert app["installs"][0]["icon"] == png_uri
    # list_apps 与 get_app 共用同一条兜底逻辑，且不按版本发起额外查询
    queries: list[str] = []
    original_query = store.query

    def counting_query(sql, params=()):
        queries.append(sql)
        return original_query(sql, params)

    monkeypatch.setattr(store, "query", counting_query)
    listed = service.list_apps()
    assert listed["apps"][0]["installs"][0]["icon"] == png_uri
    assert len([sql for sql in queries if "source_catalog" in sql]) == 1

    # 安装自带图标优先，目录缓存不覆盖
    store.execute("UPDATE installs SET icon = ? WHERE id = ?", ("local-icon", install["id"]))
    assert service.get_app("src-1-demo")["installs"][0]["icon"] == "local-icon"
    store.execute("UPDATE installs SET icon = '' WHERE id = ?", (install["id"],))

    # 任意文件路径或非 data:image 内容都不能兜底
    for bad_icon in (
        "C:/icons/demo.png",
        "/data/icons/demo.png",
        "https://example.invalid/demo.png",
        "data:text/html;base64,AAAA",
    ):
        store.execute(
            "UPDATE source_catalog SET icon = ? WHERE source_id = 'src-1' AND app_key = 'Demo'",
            (bad_icon,),
        )
        assert service.get_app("src-1-demo")["installs"][0]["icon"] == ""

    # 超过 256 KiB 的 data:image 也不兜底
    oversized = "data:image/png;base64," + ("A" * (256 * 1024))
    store.execute(
        "UPDATE source_catalog SET icon = ? WHERE source_id = 'src-1' AND app_key = 'Demo'",
        (oversized,),
    )
    assert service.get_app("src-1-demo")["installs"][0]["icon"] == ""

    # 恢复正确图标，但版本不匹配时不能错配
    store.execute(
        "UPDATE source_catalog SET icon = ? WHERE source_id = 'src-1' AND app_key = 'Demo'",
        (png_uri,),
    )
    second = service.register_managed_install(
        app_id="src-1-demo",
        app_key="Demo",
        version="2.0.0",
        name="Demo",
        install_path=str(root),
        entry="demo.exe",
        source_id="src-1",
    )
    by_version = {item["version"]: item for item in service.get_app("src-1-demo")["installs"]}
    assert by_version["1.0.0"]["icon"] == png_uri
    assert by_version["2.0.0"]["icon"] == ""
    assert second["has_bundle"] is False
